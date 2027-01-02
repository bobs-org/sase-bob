"""The one adapter for sase's Python internals.

The dispatch bridge talks to SASE two ways. Read-only facts come from SASE's
machine-readable CLI (:mod:`bob_sase.sase_client`). Everything that needs
sase's Python surface lives **here and only here**: drafting, looking up,
closing, and handing ``bob`` beads to triage; canceling a bead along with its
agents; creating, polling, and cancelling launch gates; submitting a launch;
looking up a named agent; and posting a failure notification. Each function
has a ``contract`` test that runs against the installed sase, so a sase change
breaks exactly this file.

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

import inspect
import json
import re
import subprocess
import time
from collections import Counter
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AbstractContextManager, contextmanager, suppress
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, tzinfo
from functools import lru_cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol
from uuid import uuid4

from bob_sase.asks import DONE_LEAD, UPDATE_LEAD, note_for_epic
from bob_sase.config import BobSaseConfig
from bob_sase.errors import BobSaseError
from bob_sase.stats import BeadClose, BobBead, StoreUnreadable
from bob_sase.task_types import (
    BOB_DEFAULT_SIZE,
    BOB_TASK_FIELD,
    BOB_TASK_TYPE,
    PROSE_FIELDS,
    QUESTION_FIELD,
    is_question_bead,
    task_type_spec,
)

if TYPE_CHECKING:
    from bob_sase.ledger import Request
    from bob_sase.scan import Refusal


#: The lease workflow and publication author the bridge's bead writes carry.
DRAFT_WORKFLOW: Final = "bob_dispatch:draft"
DRAFT_AUTHOR: Final = "bob-dispatch"
#: Why a drafted bead exists (its ``creation_reason``).
CREATION_REASON: Final = "Bob #agent request"
#: The relation of every Bob link that sase has no directed relation for.
RELATED_RELATION: Final = "related"
#: Bob labels that sase knows from the other end: ``A implemented by B`` is stored as
#: ``B implements A``.
INVERSE_RELATIONS: Final = {
    "implemented by": "implements",
    "superseded by": "supersedes",
}
#: Origins of a link that a person, a migration, or a rule wrote on purpose. The rest
#: only record that an agent read or cited something.
CURATED_LINK_ORIGINS: Final = frozenset({"manual", "migrated", "derived"})
#: sase's limit on a link's reason.
LINK_REASON_CHARS: Final = 240
#: First line of the note that attaches copies of linked tasks. Recovery knows the note
#: by it, so rewording it would hold every interrupted draft that already has one.
LINKED_COPIES_LEAD: Final = "Linked tasks copied from Bob, for context."
#: How the note about tasks linked after dispatch opens. Recovery skips it too.
LATE_LINKS_LEAD: Final = "Linked since dispatch, for context."
#: How the note opens that carries a task's new files when no agent has to hear of them.
NEW_FILES_LEAD: Final = "New attachments mirrored from the Bob task."
#: The notes that a bead gets on top of its draft, by their first line.
_LATER_LEADS: Final = frozenset(
    {LINKED_COPIES_LEAD, LATE_LINKS_LEAD, UPDATE_LEAD, DONE_LEAD, NEW_FILES_LEAD}
)
#: What the note of copies says when the store refuses the files. The rows already name
#: them, and sase never lets that field change.
LOST_COPIES: Final = (
    "The copies could not be attached. Ignore the snapshot names in Linked Tasks."
)
#: The resolution a dropped or cancelled ``bob`` bead closes with. sase's
#: resolutions are ``done``, ``canceled``, and ``superseded``.
CANCELED_RESOLUTION: Final = "canceled"
#: When a bead closes that a run works on, as sase stores it with the run's own bead.
CLOSE_WHEN_DONE: Final = "when_done"
CLOSE_NEVER: Final = "never"
#: The bead status that hands a bead to TaskTriage.
READY_STATUS: Final = "ready"
#: Who a launch gate says created it, and who cancels it.
GATE_SOURCE: Final = "bob_dispatch"
#: The launch origin sase records for a gate-approved bridge launch.
LAUNCH_ORIGIN: Final = "api"


class SaseApiError(BobSaseError):
    """A sase call the bridge depends on failed (no message: it may quote text)."""

    def __init__(self, operation: str, cause: BaseException | None = None) -> None:
        kind = type(cause).__name__ if cause is not None else "refused"
        super().__init__(f"sase {operation} failed ({kind})")
        self.operation = operation
        self.code = f"{operation}:{kind}"


class TurnBeadConflictError(SaseApiError):
    """The turn cannot accept this bead because of a conflicting binding."""


class BeadTakeoverRefused(SaseApiError):
    """SASE's takeover rule refused to hand the bead to this agent."""

    def __init__(
        self,
        message: str,
        *,
        hint: str | None = None,
        cause: BaseException | None = None,
    ) -> None:
        BobSaseError.__init__(self, message, hint=hint)
        self.operation = "claim_running_bead"
        self.code = "takeover_refused"
        self.cause = cause


PlanBeadState = Literal["open", "closed", "missing", "unreadable"]


@dataclass(frozen=True)
class PlanBeadTarget:
    """The bead named by a plan file, as its store has it now."""

    id: str
    state: PlanBeadState
    bead: BeadRecord | None = None


@dataclass(frozen=True)
class PlanTargetFacts:
    """What a plan file belongs to: project, planner, tier, bead, approval."""

    path: Path
    tier: str | None
    project: str | None
    planner: str | None
    bead: PlanBeadTarget | None
    awaiting_approval: str | None = None


@dataclass(frozen=True)
class RunningClaimOutcome:
    """Result of claiming an existing bead for a running agent through SASE."""

    bead: BeadRecord
    taken_over_from: str | None = None
    notice: str | None = None


class PlanResolver(Protocol):
    """Locate and resolve SASE plan files (:class:`SasePlanResolver`)."""

    def locate(self, selector: str) -> tuple[Path, ...]: ...

    def resolve(self, path: Path) -> PlanTargetFacts: ...


class RunningBeadClaimer(Protocol):
    """Route and claim an existing bead for a running agent."""

    def project_keys(self, bead_id: str) -> frozenset[str]: ...

    def check_takeover(
        self,
        project: str,
        bead_id: str,
        *,
        agent_name: str,
        session: str | None = None,
    ) -> None: ...

    def claim(
        self,
        project: str,
        bead_id: str,
        *,
        agent_name: str,
        artifacts_dir: Path,
        session: str | None = None,
        run_id: str | None = None,
    ) -> RunningClaimOutcome: ...


def same_agent_owner(left: str, right: str) -> bool:
    """Whether two spellings name the same current-owner SASE agent."""
    left_s, right_s = left.strip(), right.strip()
    if not left_s or not right_s:
        return False
    if left_s == right_s:
        return True
    try:
        from sase.bead.force_reuse import same_current_owner_agent_name

        return bool(same_current_owner_agent_name(left_s, right_s))
    except Exception:
        return False


def _split_takeover_refusal(exc: BaseException) -> tuple[str, str | None]:
    text = str(exc).strip()
    if not text:
        return ("bead takeover was refused", None)
    first, sep, rest = text.partition("\n")
    hint = rest.strip() if sep and rest.strip() else None
    return (first.strip(), hint)


class SasePlanResolver:
    """Locate and inspect plans through SASE's plan-target helpers."""

    def locate(self, selector: str) -> tuple[Path, ...]:
        try:
            from sase.main.plan_pending_diagnosis import locate_plan_candidates

            return tuple(locate_plan_candidates(selector))
        except Exception as exc:
            raise SaseApiError("locate_plans", exc) from exc

    def resolve(self, path: Path) -> PlanTargetFacts:
        try:
            from sase.plan_target import resolve_plan_target

            target = resolve_plan_target(path)
        except Exception as exc:
            raise SaseApiError("resolve_plan", exc) from exc
        bead = None
        if target.bead is not None:
            bead = PlanBeadTarget(
                id=str(target.bead.id),
                state=target.bead.state,
                bead=(
                    None
                    if target.bead.issue is None
                    else BeadRecord.of(target.bead.issue)
                ),
            )
        return PlanTargetFacts(
            path=Path(target.path),
            tier=target.tier,
            project=target.project,
            planner=target.planner,
            bead=bead,
            awaiting_approval=target.awaiting_approval,
        )


class SaseRunningBeadClaimer:
    """Claim an existing bead for a running agent through SASE's takeover rule."""

    def project_keys(self, bead_id: str) -> frozenset[str]:
        return bead_project_keys(bead_id)

    def check_takeover(
        self,
        project: str,
        bead_id: str,
        *,
        agent_name: str,
        session: str | None = None,
    ) -> None:
        try:
            from sase.agent.bead_takeover import (
                BeadTakeoverRefusedError,
                refuse_held_bead,
            )
        except ImportError as exc:
            raise SaseApiError("check_takeover", exc) from exc
        try:
            refuse_held_bead(project, bead_id, session or agent_name)
        except BeadTakeoverRefusedError as exc:
            message, hint = _split_takeover_refusal(exc)
            raise BeadTakeoverRefused(message, hint=hint, cause=exc) from exc
        except Exception as exc:
            raise SaseApiError("check_takeover", exc) from exc

    def claim(
        self,
        project: str,
        bead_id: str,
        *,
        agent_name: str,
        artifacts_dir: Path,
        session: str | None = None,
        run_id: str | None = None,
    ) -> RunningClaimOutcome:
        try:
            from sase.agent.bead_takeover import BeadTakeoverRefusedError
            from sase.agent.running_bead_claim import (
                RunningBeadClaim,
                claim_bead_for_running_agent,
            )
        except ImportError as exc:
            raise SaseApiError("claim_running_bead", exc) from exc
        try:
            claimed: RunningBeadClaim = claim_bead_for_running_agent(
                project,
                bead_id,
                agent_name=agent_name,
                artifacts_dir=artifacts_dir,
                session=session,
                run_id=run_id,
            )
        except BeadTakeoverRefusedError as exc:
            message, hint = _split_takeover_refusal(exc)
            raise BeadTakeoverRefused(message, hint=hint, cause=exc) from exc
        except Exception as exc:
            raise SaseApiError("claim_running_bead", exc) from exc
        return RunningClaimOutcome(
            bead=BeadRecord.of(claimed.issue),
            taken_over_from=claimed.taken_over_from,
            notice=claimed.notice,
        )


def bind_turn_bead(
    artifacts_dir: Path, bead_id: str, *, env: Mapping[str, str] | None = None
) -> bool:
    """Bind once via SASE. Return False on an identical replay."""
    try:
        from sase.agent.bead_binding import (
            BeadBindingConflictError,
            BeadBindingError,
            BindTurnBeadResult,
        )
        from sase.agent.bead_binding import bind_turn_bead as bind
    except ImportError as exc:
        raise SaseApiError("bind_turn_bead", exc) from exc

    try:
        result: BindTurnBeadResult = bind(artifacts_dir, bead_id, env=env)
    except BeadBindingConflictError as exc:
        raise TurnBeadConflictError("bind_turn_bead", exc) from exc
    except BeadBindingError as exc:
        raise SaseApiError("bind_turn_bead", exc) from exc
    return result.changed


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
class BeadReturnFacts:
    """The return record harvest reads off a bead, if one was recorded."""

    outcome: str
    summary: str = ""
    verify: str = ""
    evidence: tuple[str, ...] = ()
    no_evidence: str | None = None
    #: The answer receipt a question bead needs: a digest, never the answer.
    answer_digest: str | None = None
    #: Who recorded the return and in which run, when sase stored them.
    recorded_by: str | None = None
    run: str | None = None

    @property
    def has_evidence(self) -> bool:
        return bool(self.evidence)

    @property
    def declined(self) -> bool:
        return self.outcome == "declined"

    def evidence_payload(self) -> object | None:
        """The ``bob agents update --evidence-json`` payload, or ``None``."""
        if self.evidence:
            return list(self.evidence)
        if self.no_evidence:
            return {"no_evidence": self.no_evidence}
        return None


@dataclass(frozen=True)
class StoredAttachment:
    """One attachment on a stored bead, for mirror-recovery comparison.

    Compared by name, digest, size, MIME type, and audience: a file that changed under
    the same path (same name, different digest or size) never counts as the
    frozen draft's recovery, and a visibility change never adopts silently.
    """

    name: str
    sha256: str
    size_bytes: int = 0
    visibility: str = "private"
    mime_type: str = ""

    def matches(self, other: Mapping[str, Any]) -> bool:
        """True when a draft wire describes exactly this stored object."""
        try:
            size = int(other.get("size_bytes", other.get("size", -1)))
        except (TypeError, ValueError):
            return False
        return (
            str(other.get("name", "")) == self.name
            and str(other.get("sha256", "")) == self.sha256
            and size == self.size_bytes
            and bool(self.mime_type.strip())
            and other.get("mime_type") == self.mime_type
            and str(other.get("visibility", "")) == self.visibility
        )


@dataclass(frozen=True)
class WorksOn:
    """The bead that another bead's run works on, and when the run closes it."""

    bead_id: str
    close: str


@dataclass(frozen=True)
class BeadRecord:
    """The facts of one bead the bridge acts on."""

    id: str
    status: str
    task_type: str
    external_ref: str
    fields: Mapping[str, str] = field(default_factory=dict)
    #: The bead title (a ``bob`` bead's is the snapshot title) and size.
    title: str = ""
    size: str = ""
    #: The model stored at creation; empty lets sase pick one from ``size``.
    model: str = ""
    #: The worker-facing description. Harvest scans it, and the prose fields,
    #: for leftover link syntax before any note write.
    description: str = ""
    #: Host-run identity stamped on a close, when sase recorded one.
    close_provenance: Mapping[str, str] | None = None
    #: Close resolution (``done``, ``canceled``, ``superseded``), when closed.
    resolution: str | None = None
    #: The worker's return, when ``sase bead return`` recorded one.
    return_record: BeadReturnFacts | None = None
    #: Assigned agent name (e.g. ``<bead-id>.final``), when populated.
    assignee: str | None = None
    #: The generated initial note text, when the bead was drafted with one.
    initial_note: str = ""
    #: The stored attachment roster, for retry-recovery comparison. Neither this nor
    #: the initial note counts a note about linked tasks or a later edit.
    attachments: tuple[StoredAttachment, ...] = ()
    #: Every file on the bead, whichever note holds it: its name and sha256.
    files: Mapping[str, str] = field(default_factory=dict)
    #: The initial note identifies the mirror files within the current roster.
    initial_attachments: tuple[StoredAttachment, ...] = ()
    #: sase refuses a ``done`` close until the return has an answer receipt.
    requires_answer: bool = False
    #: ``task``, ``plan`` or ``phase``; a plan also has a tier, such as ``epic``.
    issue_type: str = "task"
    tier: str = ""
    #: The beads this one waits for, finished ones included.
    dependencies: tuple[str, ...] = ()
    close_reason: str = ""
    #: The bead this one's run works on. An older sase never sets it.
    works_on: WorksOn | None = None

    @property
    def is_closed(self) -> bool:
        return self.status == "closed"

    @property
    def delivered_by(self) -> str | None:
        """The run ID recognized by SASE in this bead's close reason."""
        try:
            from sase.core.bead_read_facade import delivered_by

            return delivered_by(self.close_reason)
        except Exception as exc:
            raise SaseApiError("bead_delivered_by", exc) from exc

    @property
    def in_progress(self) -> bool:
        return self.status == "in_progress"

    @property
    def closed_done(self) -> bool:
        """A ``done`` close (the default resolution when none is stored)."""
        if not self.is_closed:
            return False
        return self.resolution in (None, "", "done")

    @property
    def held_for_answer(self) -> bool:
        """Open with a ``done`` return that lacks the answer receipt it needs."""
        recorded = self.return_record
        return (
            self.requires_answer
            and not self.is_closed
            and recorded is not None
            and recorded.outcome == "done"
            and recorded.answer_digest is None
        )

    @property
    def finished(self) -> bool:
        """The worker is done: a ``done`` close, or one only the answer holds up.

        Harvest reads this and not :attr:`closed_done`, so a question judged by
        its answer reads the same whether or not sase refused its close.
        """
        return self.closed_done or self.held_for_answer

    @classmethod
    def of(cls, issue: Any) -> BeadRecord:
        status = getattr(issue.status, "value", issue.status)
        size = getattr(issue, "size", None)
        size = getattr(size, "value", size)
        provenance = getattr(issue, "close_provenance", None)
        resolution = getattr(issue, "resolution", None)
        resolution = getattr(resolution, "value", resolution)
        return cls(
            id=str(issue.id),
            status=str(status),
            task_type=str(issue.task_type or ""),
            external_ref=str(issue.external_ref or ""),
            fields=dict(issue.task_type_fields or {}),
            title=str(getattr(issue, "title", "") or ""),
            size=str(size or ""),
            model=str(getattr(issue, "model", "") or ""),
            description=str(getattr(issue, "description", "") or ""),
            close_provenance=_provenance(provenance),
            resolution=None if resolution in (None, "") else str(resolution),
            return_record=_return_facts(getattr(issue, "return_record", None)),
            assignee=_optional_text(getattr(issue, "assignee", None)),
            initial_note=_initial_note_text(issue),
            attachments=_stored_attachments(issue),
            files=_every_file(issue),
            initial_attachments=_initial_attachments(issue),
            requires_answer=bool(getattr(issue, "close_requires_answer", False)),
            issue_type=_enum_text(getattr(issue, "issue_type", None)) or "task",
            tier=_enum_text(getattr(issue, "tier", None)),
            dependencies=tuple(
                str(item.depends_on_id) for item in getattr(issue, "dependencies", ())
            ),
            close_reason=str(getattr(issue, "close_reason", "") or ""),
            works_on=_works_on(getattr(issue, "works_on", None)),
        )


@dataclass(frozen=True)
class NamedBead:
    """A bead that a Bob task names, with the open beads it waits for."""

    record: BeadRecord
    blockers: tuple[BeadRecord, ...] = ()


def _enum_text(value: Any) -> str:
    return str(getattr(value, "value", value) or "")


def _works_on(value: Any) -> WorksOn | None:
    """Copy sase's record. A ``close`` that is not known here counts as ``never``."""
    if value is None:
        return None
    read = value.get if isinstance(value, Mapping) else partial(getattr, value)
    bead_id = str(read("bead_id", "") or "")
    close = _enum_text(read("close", ""))
    if not bead_id:
        return None
    return WorksOn(bead_id, close if close == CLOSE_WHEN_DONE else CLOSE_NEVER)


def _note_text(note: Any) -> str:
    text = getattr(note, "text", note)
    if isinstance(text, str):
        return text
    return str(getattr(note, "body", "") or "")


def _note_lead(note: Any) -> str:
    return _note_text(note).split("\n", 1)[0]


def _task_notes(issue: Any) -> list[Any]:
    """The bead's notes without the ones the bridge adds after the draft.

    Linked tasks, and the task itself, change later. Recovery compares a bead with its
    draft, so it reads the bead as if it had none of those notes.
    """
    return [
        note
        for note in getattr(issue, "notes", ()) or ()
        if _note_lead(note) not in _LATER_LEADS
    ]


def _initial_note_text(issue: Any) -> str:
    """The first note's text, when the bead was drafted with an initial note."""
    notes = _task_notes(issue)
    return _note_text(notes[0]) if notes else ""


def _attachment_record(attachment: Any) -> StoredAttachment | None:
    """One attachment as a comparable record, or None when unusable."""
    name = str(getattr(attachment, "name", "") or "")
    sha256 = str(getattr(attachment, "sha256", "") or "")
    if not name or not sha256:
        return None
    try:
        size = int(getattr(attachment, "size_bytes", 0) or 0)
    except (TypeError, ValueError):
        size = 0
    visibility = getattr(attachment, "visibility", None)
    visibility = getattr(visibility, "value", visibility)
    return StoredAttachment(
        name=name,
        sha256=sha256,
        size_bytes=size,
        visibility=str(visibility or "private"),
        mime_type=str(getattr(attachment, "mime_type", "") or ""),
    )


def _initial_attachments(issue: Any) -> tuple[StoredAttachment, ...]:
    """The first note's own attachment descriptors, for mirror recovery."""
    notes = _task_notes(issue)
    if not notes:
        return ()
    found: list[StoredAttachment] = []
    for attachment in getattr(notes[0], "attachments", ()) or ():
        record = _attachment_record(attachment)
        if record is not None:
            found.append(record)
    by_name: dict[str, StoredAttachment] = {}
    for item in found:
        by_name[item.name] = item
    return tuple(by_name[name] for name in sorted(by_name))


def _stored_attachments(issue: Any) -> tuple[StoredAttachment, ...]:
    """The bead's current attachment roster as comparable records."""
    found: list[StoredAttachment] = []
    for note in _task_notes(issue):
        for attachment in getattr(note, "attachments", ()) or ():
            record = _attachment_record(attachment)
            if record is not None:
                found.append(record)
    # The latest note wins per name, matching the shared roster helper.
    by_name: dict[str, StoredAttachment] = {}
    for item in found:
        by_name[item.name] = item
    return tuple(by_name[name] for name in sorted(by_name))


def _every_file(issue: Any) -> dict[str, str]:
    """Each file on the bead, by name. The latest note wins, as in sase's roster."""
    return {
        record.name: record.sha256
        for note in getattr(issue, "notes", ()) or ()
        for attachment in getattr(note, "attachments", ()) or ()
        if (record := _attachment_record(attachment)) is not None
    }


def draft_manifest_matches(draft: BeadDraft, record: BeadRecord) -> bool:
    """True when ``record`` carries exactly the draft's frozen attachment set.

    Compared by name, digest, size, MIME type, and audience: a file that changed under
    the same path, or a visibility change, never counts as a recovery. When
    attachments exist, only the generated initial mirror note is compared;
    later bead notes do not take part in recovery matching.
    """
    expected = tuple(dict(item) for item in draft.attachments)
    if not expected:
        return not record.attachments and not draft.initial_note
    if not draft.initial_note or record.initial_note != draft.initial_note:
        return False
    # A later upload cannot fill a gap in the generated mirror note.
    initial = record.initial_attachments
    if len(expected) != len(initial):
        return False
    by_name = {str(wire.get("name", "")): wire for wire in expected}
    current = {item.name: item for item in record.attachments}
    return all(
        item.name in by_name
        and item.matches(by_name[item.name])
        and current.get(item.name) == item
        for item in initial
    )


def _provenance(value: object) -> Mapping[str, str] | None:
    if not isinstance(value, Mapping):
        return None
    return {str(key): str(item) for key, item in value.items() if item is not None}


def _return_facts(value: object) -> BeadReturnFacts | None:
    if value is None:
        return None
    if isinstance(value, BeadReturnFacts):
        return value
    outcome = getattr(value, "outcome", None)
    outcome = getattr(outcome, "value", outcome)
    if not isinstance(outcome, str) or not outcome.strip():
        return None
    evidence = getattr(value, "evidence", ()) or ()
    no_evidence = getattr(value, "no_evidence", None)
    answer_digest = getattr(value, "answer_digest", None)
    recorded_by = _optional_text(getattr(value, "recorded_by", None))
    run = _optional_text(getattr(value, "run", None))
    return BeadReturnFacts(
        outcome=outcome.strip(),
        summary=str(getattr(value, "summary", "") or ""),
        verify=str(getattr(value, "verify", "") or ""),
        evidence=tuple(str(item) for item in evidence if item is not None),
        no_evidence=None if no_evidence is None else str(no_evidence),
        answer_digest=None if answer_digest is None else str(answer_digest),
        recorded_by=recorded_by,
        run=run,
    )


@dataclass(frozen=True)
class BeadDraftLink:
    """One Bob link the draft records as a SASE link once the bead has an ID.

    ``target`` is ``bead:<id>``. The bead whose task holds the link is on the left:
    the drafted one, unless ``incoming``.
    """

    target: str
    label: str
    sentence: str = field(default="", repr=False)
    incoming: bool = False

    @property
    def target_id(self) -> str:
        return self.target.removeprefix("bead:")

    @property
    def inverse_relation(self) -> str | None:
        """sase's name for the label as read from its right-hand end, if any."""
        key = " ".join(self.label.split()).rstrip(": ").casefold()
        return INVERSE_RELATIONS.get(key)

    def reason(self, bead_id: str) -> str:
        """``<left bead> — <label> → <right bead>``, then the label's sentence.

        It names both beads because sase shows one reason on both. The sentence is cut
        to fit, then the label, and never an ID.
        """
        left, right = bead_id, self.target_id
        if self.incoming:
            left, right = right, left
        room = LINK_REASON_CHARS - len(f"{left} —  → {right}")
        head = f"{left} — {_clip(self.label, room)} → {right}"
        room = LINK_REASON_CHARS - len(f"{head} · ")
        if not self.sentence or room < 2:
            return head
        return f"{head} · {_clip(self.sentence, room)}"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@dataclass(frozen=True)
class BeadDraft:
    """One ``bob`` bead the bridge would create."""

    title: str
    description: str
    external_ref: str
    fields: Mapping[str, str]
    size: str = BOB_DEFAULT_SIZE
    #: The task-worker model, which sase prefers over ``size``. Empty stores
    #: none. A model the ``sase`` block sets still wins at launch.
    model: str = ""
    creation_reason: str = CREATION_REASON
    works_on: WorksOn | None = None
    #: The bead of the run before this one: a redo's prior generation, or with
    #: ``follows`` the last run on the same task. The draft writes a ``derives-from``
    #: bead link to it. A redo is not drafted without that link. A run that follows
    #: another one is, and its last run can be in another project.
    derives_from: str | None = None
    follows: bool = False
    #: The generated initial bead note with ``@attachment:<name>`` tokens.
    #: Empty for text-only tasks; the store phase sets it from the shared
    #: projection together with ``attachments`` below.
    initial_note: str | None = None
    #: One wire descriptor per distinct mirrored attachment, as the host
    #: ``initial_attachments`` manifest expects. Empty for text-only tasks.
    attachments: tuple[Mapping[str, Any], ...] = ()
    #: Bound Bob-relation targets rewritten to beads in this store.
    links: tuple[BeadDraftLink, ...] = ()
    #: One wire per uploaded copy of a linked task. The rows in ``fields`` name them.
    #: They get a note of their own, which recovery ignores.
    copies: tuple[Mapping[str, Any], ...] = ()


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
    repaired: bool = False
    #: Linked beads that the created or repaired bead has no link to, because it was
    #: not written.
    unlinked: frozenset[str] = frozenset()


@dataclass(frozen=True)
class LateLinks:
    """What one late check would add to a bead: links, and at most one note."""

    links: tuple[BeadDraftLink, ...] = ()
    #: Names the new linked tasks that have no bead. Empty writes no note.
    note: str = field(default="", repr=False)
    #: One wire per file the note attaches.
    attachments: tuple[Mapping[str, Any], ...] = field(default=(), repr=False)
    #: The run has not begun, as far as the ledger knows. A bead that says otherwise
    #: gets no note, because its agent would have to stop and read it.
    before_run: bool = False


@dataclass(frozen=True)
class LateResult:
    """What the bead has after one late write."""

    #: Beads it links to now, whoever wrote the link.
    linked: frozenset[str] = frozenset()
    #: The note is on it.
    noted: bool = False
    #: Links and notes this write added, and those the store refused.
    links_added: int = 0
    notes_added: int = 0
    failed: int = 0


@dataclass(frozen=True)
class TaskUpdate:
    """The task text a bead should hold now, and at most one note about it."""

    text: str = field(repr=False)
    #: The text this one was compared with. A bead that says something else by then is
    #: left alone, and compared again.
    replaces: str = field(repr=False)
    #: The new title, when the bridge wrote the old one and it changed.
    title: str | None = field(default=None, repr=False)
    #: Tells the agent what changed. Empty when no agent has to hear of it.
    note: str = field(default="", repr=False)
    #: One wire per file that is new on the bead.
    attachments: tuple[Mapping[str, Any], ...] = field(default=(), repr=False)
    #: The launch was submitted. A bead that says so itself counts, too.
    launched: bool = False
    #: The notes about changes that the ledger knows. Any other is one that an
    #: interrupted update wrote.
    known_notes: frozenset[str] = frozenset()


@dataclass(frozen=True)
class TaskUpdated:
    """What a bead has after one :class:`TaskUpdate`."""

    #: It holds the text. False when it was closed or changed in the meantime.
    current: bool = False
    #: Its commit reached the store's remote, or there is none.
    published: bool = False
    #: The notes about changes that the ledger did not know.
    note_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class NotesCopied:
    """Notes of one bead that an epic has, too."""

    #: Their commit reached the store's remote, or there is none.
    published: bool = False
    #: The epic's note for each note that has one, by the ID of the original.
    copies: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class NoteRead:
    """Whether every agent that has to read a note has read it."""

    read: bool = False
    #: When the last of them did. ``None`` when the note was there before they started.
    at: datetime | None = None


#: The IDs of notes, by the bead that holds them.
NotesByBead = Mapping[str, Collection[str]]


@dataclass(frozen=True)
class FollowerRecord:
    """One agent that works on a bead without returning it. All its tries count as one.

    ``state`` is sase's word. Only an agent that ended has a result.
    """

    name: str
    state: str
    model: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    tries: int = 1
    summary: str | None = None
    refs: tuple[str, ...] = ()
    more_refs: int = 0

    @property
    def ended(self) -> bool:
        return self.state in ("done", "failed", "stopped")

    @property
    def may_go_on(self) -> bool:
        """Whether this machine still expects a result from it.

        Nobody here learns the end of an agent on another machine, or of one whose run
        record is gone, unless it is saved on the bead. Then the state says so.
        """
        return self.state in ("working", "asking", "waiting")


class Beads(Protocol):
    """The bead calls the dispatch stages make (:class:`SaseBeads`)."""

    def draft(
        self, project: str, external_ref: str, draft: BeadDraft | None
    ) -> DraftResult: ...

    def bead(
        self, project: str, bead_id: str, *, fresh: bool = False
    ) -> BeadRecord | None: ...

    def named_bead(self, project: str, bead_id: str) -> NamedBead | None: ...

    def confirm_run(self, project: str, run: BeadRecord) -> str: ...

    def attach(
        self,
        project: str,
        run_id: str,
        named: WorksOn | None,
        external_ref: str,
        *,
        redo: Mapping[str, str] | None = None,
    ) -> Refusal | None: ...

    def issues(self, project: str) -> list[dict[str, Any]]: ...

    def issue_tree(self, project: str) -> list[dict[str, Any]]: ...

    def close(
        self,
        project: str,
        bead_id: str,
        *,
        reason: str,
        withdrawal: Request | None = None,
    ) -> BeadRecord: ...

    def commit_canceled_draft(self, project: str, request: Request) -> None: ...

    def assign_in_progress(
        self, project: str, bead_id: str, *, assignee: str
    ) -> BeadRecord: ...

    def complete_verified_research(
        self, project: str, bead_id: str, *, canonical_ref: str, canonical_label: str
    ) -> BeadRecord: ...

    def hand_to_triage(self, project: str, bead_id: str) -> BeadRecord: ...

    def add_late_links(
        self, project: str, bead_id: str, late: LateLinks
    ) -> LateResult: ...

    def update_task(
        self, project: str, bead_id: str, update: TaskUpdate
    ) -> TaskUpdated: ...

    def remind_done(self, project: str, bead_id: str, note: str) -> TaskUpdated: ...

    def copy_notes(
        self,
        project: str,
        bead_id: str,
        epic_id: str,
        note_ids: Sequence[str],
        *,
        known: Collection[str] = (),
    ) -> NotesCopied: ...

    def note_reads(self, project: str, notes: NotesByBead) -> dict[str, NoteRead]: ...

    def followers(self, project: str, bead_id: str) -> tuple[FollowerRecord, ...]: ...


def find_bead(beads: Beads, project: str, bead_id: str) -> BeadRecord | None:
    """Retry a miss once against the refreshed store. Let refresh errors defer."""
    bead = beads.bead(project, bead_id)
    if bead is None:
        return beads.bead(project, bead_id, fresh=True)
    return bead


#: A launch gate's lifecycle as the bridge reads it.
GateState = Literal["missing", "pending", "answered", "cancelled"]


@dataclass(frozen=True)
class GateRef:
    """A launch gate sase created (or already had) for one request ID."""

    request_id: str
    notification_id: str | None


class Gates(Protocol):
    """The gate calls the launch-gate stage makes (:class:`SaseGates`)."""

    def create(self, spec: Mapping[str, Any]) -> GateRef: ...

    def state(self, request_id: str) -> GateState: ...

    def cancel(self, request_id: str, *, reason: str) -> bool: ...

    def command_script(self, body: str) -> str: ...

    def presentation(self, request_id: str) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class LaunchAck:
    """sase's acknowledgement of a submitted launch: its proc."""

    proc_id: str
    status: str


class Launcher(Protocol):
    """The launch call a Launch answer makes (:class:`SaseLauncher`)."""

    def submit(self, project: str, bead_id: str) -> LaunchAck: ...


# --------------------------------------------------------------------------- #
# Field validation
# --------------------------------------------------------------------------- #


#: The smallest spec that needs both section features.
_SECTION_PROBE_SPEC: Final[Mapping[str, Any]] = {
    "schema_version": 1,
    "task_type": "section_probe",
    "label": "Section probe",
    "summary": "Checks that the installed sase supports section fields.",
    "when_to_use": "Never. sase-bob validates this spec and discards it.",
    "agent_creatable": False,
    "create_refusal": "This type exists only to probe the installed sase.",
    "fields": [
        {
            "name": "text",
            "required": False,
            "type": "string",
            "label": "Text",
            "help": "Section text",
            "role": ["data", "section"],
            "quoted_data": True,
        }
    ],
}


@lru_cache(maxsize=1)
def task_type_sections_available() -> bool:
    """True when the installed sase can store and show section fields.

    That takes both halves: the section adapter bead surfaces render with,
    and a validator that accepts ``section`` and ``quoted_data``. The answer
    is cached for the process, so the ``bob`` spec and the beads drafted
    against it can never disagree. Any failure means no.
    """
    try:
        from sase.task_types import render_task_type_sections, validate_task_type_spec

        validate_task_type_spec(_SECTION_PROBE_SPEC)
    except Exception:
        return False
    return callable(render_task_type_sections)


@lru_cache(maxsize=1)
def task_updates_available() -> bool:
    """True when the installed sase lets the bridge replace a bead's task text.

    An older one ignores the ``mutable`` mark and refuses every edit, or cannot say who
    has read a note. The answer is cached for the process, and any failure means no.
    """
    try:
        from sase.bead.changes.origin import bead_event_origin
        from sase.bead.changes.signals import publish_changes
        from sase.task_types import mutable_task_type_field_names

        mutable = mutable_task_type_field_names(task_type_spec())
    except Exception:
        return False
    return (
        BOB_TASK_FIELD in mutable
        and _note_deliveries() is not None
        and callable(bead_event_origin)
        and callable(publish_changes)
    )


@lru_cache(maxsize=1)
def contributions_available() -> bool:
    """True when the installed sase can say what each follower of a bead did.

    The answer is cached for the process, and any failure means no.
    """
    try:
        from sase.bead.changes.followers import bead_readers, first_try
        from sase.bead.changes.session import change_session_name
        from sase.bead.followers import load_followers
    except Exception:
        return False
    return all(
        map(callable, (bead_readers, first_try, change_session_name, load_followers))
    )


def live_updates_on(config: BobSaseConfig) -> bool:
    """Whether an edited task updates its bead instead of holding its request."""
    return config.live_updates.enabled and task_updates_available()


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

#: The bead-link relation from a run to the one before it on the same task.
DERIVES_FROM_RELATION: Final = "derives-from"
#: Its description for a run that is no redo.
NEXT_RUN_REASON: Final = "next run on the same Bob task"


def _verify_derives_from_target(project: Any, target_ref: str) -> str:
    """Resolve the bead target accepted by ``derives-from``.

    The relation is fixed to ``derives-from`` and the target must be a bead
    the store can show; return its resolved ID so the link uses a canonical
    ``bead:<id>`` reference. Anything else raises :class:`SaseApiError` so a
    redo never mints a generation with a dangling lineage link.
    """
    if not target_ref or not target_ref.strip():
        raise SaseApiError("bead_link", ValueError("derives-from needs a bead target"))
    try:
        issue = project.show(target_ref)
    except Exception as exc:
        raise SaseApiError("bead_link", exc) from exc
    return str(issue.id)


def _outgoing_bead_derives_from(issue: Any) -> list[Any]:
    """Outgoing ``derives-from`` links whose target is another bead."""
    return [
        link
        for link in issue.links
        if link.relation == DERIVES_FROM_RELATION
        and link.direction == "out"
        and str(link.target_ref).startswith("bead:")
    ]


def _ensure_derives_from_link(
    project: Any, issue_id: str, target_id: str, *, generation: str
) -> bool:
    """Write one canonical redo lineage edge, or refuse conflicting lineage.

    Returns whether a link mutation was made. A prior interrupted draft can
    leave its bead in the store before the link write; a retry repairs that
    one missing edge before the caller is allowed to adopt the bead.
    """
    target_ref = f"bead:{target_id}"
    try:
        issue = project.show(issue_id)
    except Exception as exc:
        raise SaseApiError("bead_link", exc) from exc
    outgoing = _outgoing_bead_derives_from(issue)
    if len(outgoing) > 1 or any(link.target_ref != target_ref for link in outgoing):
        raise SaseApiError(
            "bead_link", ValueError("existing redo lineage points elsewhere")
        )
    if outgoing and outgoing[0].origin == "derived":
        return False
    project.add_link(
        str(issue.id),
        target_ref,
        DERIVES_FROM_RELATION,
        f"generation {generation} from requested changes",
        origin="derived",
    )
    return True


def _link_previous_run(project: Any, issue_id: str, previous: str) -> bool:
    """Say which run this one follows, unless the bead says so already.

    Returns whether it wrote the link. It cannot fail the draft: a run must not wait for
    ever because the bead of the last one is gone. A bead of another project is not
    looked up, because this store does not have it.
    """
    try:
        issue = project.show(issue_id)
        if _outgoing_bead_derives_from(issue):
            return False
        other = _show_or_none(project, previous)
        if other is None and _bead_prefix(previous) == _bead_prefix(str(issue.id)):
            return False
        target_id = previous if other is None else str(other.id)
        project.add_link(
            str(issue.id),
            f"bead:{target_id}",
            DERIVES_FROM_RELATION,
            NEXT_RUN_REASON,
            origin="derived",
        )
    except Exception:
        return False
    return True


#: What became of one Bob link: written now, already there in some form, naming a bead
#: this store should have and does not, or refused by the store.
LinkOutcome = Literal["added", "kept", "missing", "failed"]


def _write_bob_links(
    project: Any, issue_id: str, links: Sequence[BeadDraftLink]
) -> list[tuple[str, LinkOutcome]]:
    """Record every Bob link that can be recorded; none of them can fail its caller.

    Returns each linked bead's ID and what became of the link.
    """
    outcomes: list[tuple[str, LinkOutcome]] = []
    for link in links:
        outcome: LinkOutcome = "failed"
        with suppress(SaseApiError):
            outcome = _ensure_bob_link(project, issue_id, link)
        outcomes.append((link.target_id, outcome))
    return outcomes


def _attach_copies(
    project: Any, issue_id: str, copies: Sequence[Mapping[str, Any]]
) -> None:
    """Attach the copied linked tasks with a note of their own.

    It cannot fail the draft. When the store refuses the files, the note says so.
    """
    if not copies:
        return
    names = "\n".join(f"@attachment:{wire['name']}" for wire in copies)
    try:
        project.append_note(
            issue_id,
            f"{LINKED_COPIES_LEAD}\n\n{names}",
            author=DRAFT_AUTHOR,
            attachments=[dict(wire) for wire in copies],
        )
    except Exception:
        with suppress(Exception):
            project.append_note(
                issue_id, f"{LINKED_COPIES_LEAD}\n\n{LOST_COPIES}", author=DRAFT_AUTHOR
            )


def _ensure_bob_link(project: Any, issue_id: str, link: BeadDraftLink) -> LinkOutcome:
    """Record one Bob link in this store, unless the two beads are already linked.

    An existing link is never touched: ``related`` has one copy per pair in a store, so
    a second write would replace its reason and origin. A target in another project
    gets this bead's side only, and only that side is checked for an existing link.
    """
    try:
        issue = project.show(issue_id)
        other = _show_or_none(project, link.target_id)
    except Exception as exc:
        raise SaseApiError("bead_link", exc) from exc
    own_id = str(issue.id)
    other_id = link.target_id if other is None else str(other.id)
    if own_id == other_id:
        return "kept"
    if other is None and _bead_prefix(other_id) == _bead_prefix(own_id):
        # This store owns the ID and has no such bead, so a link would dangle.
        return "missing"
    own_ref, other_ref = f"bead:{own_id}", f"bead:{other_id}"
    source, target, relation = own_id, other_ref, link.inverse_relation
    if relation is not None and not link.incoming:
        # The other bead is the source, and only its own store can say so.
        if other is None:
            relation = None
        else:
            source, target = other_id, own_ref
    relation = relation or RELATED_RELATION
    if _links_to(issue, other_ref, relation) or (
        other is not None and _links_to(other, own_ref, relation)
    ):
        return "kept"
    try:
        project.add_link(
            source,
            target,
            relation,
            replace(link, target=other_ref).reason(own_id),
            origin="derived",
        )
    except Exception as exc:
        raise SaseApiError("bead_link", exc) from exc
    return "added"


def _show_or_none(project: Any, bead_id: str) -> Any | None:
    """The bead, or ``None`` when this store has none by that ID."""
    try:
        return project.show(bead_id)
    except KeyError:
        return None


def _bead_prefix(bead_id: str) -> str:
    """The project part of a bead ID: ``bob-cli`` for ``bob-cli-15m.1``."""
    return bead_id.partition(".")[0].rpartition("-")[0]


def _links_to(issue: Any, target_ref: str, relation: str) -> bool:
    """Whether ``issue`` holds a curated link to ``target_ref``, or this very one."""
    return any(
        item.target_ref == target_ref
        and (item.origin in CURATED_LINK_ORIGINS or item.relation == relation)
        for item in issue.links
    )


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


# --------------------------------------------------------------------------- #
# Stats: a read that leases nothing and lets no failure pass
# --------------------------------------------------------------------------- #


def stats_timezone() -> tzinfo:
    """The time zone ``sase stats project`` counts its days in."""
    try:
        from sase.core.time import get_timezone

        return get_timezone()
    except Exception as exc:
        raise SaseApiError("timezone", exc) from exc


def read_bob_beads(project: str) -> tuple[BobBead, ...]:
    """Every ``bob`` bead in ``project``'s primary bead store, refreshed first.

    Unlike :func:`machine_store`, this leases no workspace, and a refresh that fails
    raises :class:`~bob_sase.stats.StoreUnreadable` instead of leaving stale beads to
    be counted. It never writes a bead or commits. A project that never held a bead
    reads as empty.
    """
    try:
        beads_dir = _refreshed_beads_dir(project)
        if beads_dir is None:
            return ()
        from sase.bead.store_locator import open_bead_project_for_beads_dir

        with open_bead_project_for_beads_dir(beads_dir) as store:
            # Filtered inside sase's reader: a large store has thousands of others.
            _, issues = store.list_issue_page(task_types=[BOB_TASK_TYPE])
        return tuple(_bob_bead(issue) for issue in issues)
    except StoreUnreadable:
        raise
    except Exception as exc:
        kind = type(exc).__name__
        raise StoreUnreadable(f"its bead store could not be read ({kind})") from exc


def _refreshed_beads_dir(project: str) -> Path | None:
    """``project``'s refreshed bead store; ``None`` when it never had one.

    A store that should be on this host and is not raises: it is not empty.
    """
    from sase.bead.store_locator import canonical_beads_dir_for_project
    from sase.bead.sync import bead_store_git_root, refresh_bead_store
    from sase.bead.workspace import resolve_primary_workspace_for_project
    from sase.sdd.store import resolve_sdd_store, sdd_store_not_applicable
    from sase.workspace_provider.store import PRIMARY_WORKSPACE_NUM

    primary = resolve_primary_workspace_for_project(project)
    if primary is None:
        raise StoreUnreadable("its primary checkout was not found")
    store = resolve_sdd_store(primary, PRIMARY_WORKSPACE_NUM)
    if store.is_sidecar_storage and not store.kind_root("beads").is_dir():
        raise StoreUnreadable("its bead store is not cloned on this host")
    beads_dir = canonical_beads_dir_for_project(project)
    if beads_dir is None:
        if store.is_in_tree or sdd_store_not_applicable(primary):
            return None
        raise StoreUnreadable("its bead store is not on this host")
    # Beads inside the project's own repo are read as checked out: a refresh
    # would rebase the user's code.
    if store.is_in_tree:
        return beads_dir
    root = bead_store_git_root(beads_dir)
    if root is None or root.resolve() == primary.resolve():
        if store.is_sidecar_storage:
            raise StoreUnreadable("its bead store is not a clone of its own")
        return beads_dir
    try:
        refresh_bead_store(beads_dir)
    except Exception as exc:
        status = getattr(exc, "status", None)
        detail = getattr(status, "value", type(exc).__name__)
        raise StoreUnreadable(
            f"its bead store could not be refreshed ({detail})"
        ) from exc
    return beads_dir


def _bob_bead(issue: Any) -> BobBead:
    """The times of one bead: its current close and every close that was undone."""
    closes = [*issue.close_history]
    if issue.closed_at:
        closes.append(issue)
    return BobBead(
        created_at=issue.created_at,
        closes=tuple(
            BeadClose(
                closed_at=close.closed_at,
                resolution=(
                    None if close.resolution is None else _enum_text(close.resolution)
                ),
            )
            for close in closes
        ),
    )


def _draft_attachment_problems(draft: BeadDraft) -> list[tuple[str, str]]:
    """Attachment-manifest problems that refuse a create before any side effect."""
    problems: list[tuple[str, str]] = []
    wires = tuple(dict(item) for item in draft.attachments)
    if not wires and not draft.initial_note:
        return problems
    if wires and not (draft.initial_note or "").strip():
        problems.append(("initial_note", "attachments need note text"))
        return problems
    if not wires and (draft.initial_note or "").strip():
        problems.append(("attachments", "initial note needs an attachment manifest"))
        return problems
    seen: set[str] = set()
    for wire in wires:
        name = str(wire.get("name", ""))
        sha256 = str(wire.get("sha256", ""))
        visibility = str(wire.get("visibility", ""))
        if not name or name in seen:
            problems.append(("attachments", f"conflicting descriptor for {name!r}"))
            continue
        seen.add(name)
        if len(sha256) != 64 or any(
            c not in "0123456789abcdef" for c in sha256.lower()
        ):
            problems.append(("attachments", f"invalid descriptor for {name!r}"))
        if visibility not in ("public", "private"):
            problems.append(("attachments", f"invalid audience for {name!r}"))
        token = f"@attachment:{name}"
        if token not in (draft.initial_note or ""):
            problems.append(("initial_note", f"missing token for {name!r}"))
    return problems


def draft_bead(
    project: str,
    external_ref: str,
    draft: BeadDraft | None,
    *,
    open_store: StoreOpener = machine_store,
) -> DraftResult:
    """Find the beads carrying ``external_ref`` in ``project``, else create one.

    With ``draft=None`` this is a lookup only and never writes. With a draft,
    a matching bead is normally returned unchanged; one that derives from an earlier
    run gets that link if it is missing, before the caller can adopt it. A draft with an
    attachment manifest creates the bead with that initial note in one
    commit; retries reuse the frozen manifest and never rewrite another
    generation.
    """
    if draft is not None:
        if draft.external_ref != external_ref:
            raise ValueError("the draft's external_ref must be the one looked up")
        # Attachment problems are cheap and Rust-free: fail before field
        # validation so an invalid manifest never reaches a store.
        attachment_problems = _draft_attachment_problems(draft)
        if attachment_problems:
            raise FieldProblemError(attachment_problems)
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
    if result.created is not None or result.repaired:
        _schedule_convergence(project)
    return result


def _bridge_facts(fields: Mapping[str, str]) -> dict[str, str]:
    """``fields`` without the prose: what identifies one drafted generation.

    A bead drafted before the prose fields existed, or before a vault edit,
    is still the same generation. An edit can also change whether the task is a
    question, so that marker is left out too.
    """
    volatile = {*PROSE_FIELDS, QUESTION_FIELD}
    return {name: value for name, value in fields.items() if name not in volatile}


def _answer_requirement(fields: Mapping[str, str]) -> dict[str, Any]:
    """The ``create`` argument that makes a question bead need an answer.

    Empty for any other bead, and on a sase without the requirement, where
    harvest's own answer check is the only guard.
    """
    from sase.bead.model import Issue

    if not is_question_bead(fields) or not hasattr(Issue, "close_requires_answer"):
        return {}
    return {"close_requires_answer": True}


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

    created: BeadRecord | None = None
    repaired: BeadRecord | None = None
    outcomes: list[tuple[str, LinkOutcome]] = []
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
        matches = _matching_beads(project.list_issues(), external_ref)
        if matches:
            if (
                draft is not None
                and draft.derives_from
                and len(matches) == 1
                and matches[0].task_type == BOB_TASK_TYPE
                and matches[0].works_on == draft.works_on
                and _bridge_facts(matches[0].fields) == _bridge_facts(draft.fields)
            ):
                if draft.follows:
                    wrote = _link_previous_run(
                        project, matches[0].id, draft.derives_from
                    )
                else:
                    wrote = _ensure_derives_from_link(
                        project,
                        matches[0].id,
                        _verify_derives_from_target(project, draft.derives_from),
                        generation=draft.fields.get("generation", "?"),
                    )
                if wrote:
                    repaired = matches[0]
                    outcomes = _write_bob_links(project, repaired.id, draft.links)
                    mutation.commit(
                        f"chore(beads): repair bob run lineage {repaired.id}"
                    )
            if repaired is None:
                return DraftResult(matches=matches)
        elif draft is None:
            return DraftResult(matches=matches)
        else:
            target_id: str | None = None
            if draft.derives_from and not draft.follows:
                target_id = _verify_derives_from_target(project, draft.derives_from)
            manifest = [dict(item) for item in draft.attachments]
            notes_text = draft.initial_note or ""
            if manifest and not notes_text.strip():
                raise SaseApiError(
                    "bead_draft", ValueError("attachments need note text")
                )
            issue = project.create(
                draft.title,
                IssueType.TASK,
                description=draft.description,
                notes=notes_text,
                initial_attachments=manifest or None,
                external_ref=external_ref,
                size=draft.size,
                model=draft.model,
                task_type=BOB_TASK_TYPE,
                task_type_fields=dict(draft.fields),
                creation_reason=draft.creation_reason,
                **_answer_requirement(draft.fields),
                **_works_on_requirement(draft.works_on),
            )
            if target_id is not None:
                _ensure_derives_from_link(
                    project,
                    str(issue.id),
                    target_id,
                    generation=draft.fields.get("generation", "?"),
                )
            elif draft.derives_from:
                _link_previous_run(project, str(issue.id), draft.derives_from)
            outcomes = _write_bob_links(project, str(issue.id), draft.links)
            _attach_copies(project, str(issue.id), draft.copies)
            created = BeadRecord.of(issue)
            mutation.commit(f"chore(beads): draft bob bead {created.id}")
    bead = created or repaired
    if bead is None or draft is None:
        raise AssertionError("draft mutation produced neither a result nor a repair")
    unlinked = {
        target for target, outcome in outcomes if outcome in ("missing", "failed")
    }
    published, current_id = _publish(store_dir, bead.id)
    if current_id(bead.id) != bead.id:
        written = [
            link
            for link, (_, outcome) in zip(draft.links, outcomes, strict=True)
            if outcome == "added"
        ]
        unlinked |= _repair_moved_links(
            checkout, bead.id, written, current_id, operation_context=operation_context
        )
        bead = replace(bead, id=current_id(bead.id))
    if repaired is not None:
        return DraftResult(
            matches=(bead,),
            published=published,
            repaired=True,
            unlinked=frozenset(unlinked),
        )
    return DraftResult(created=bead, published=published, unlinked=frozenset(unlinked))


def _repair_moved_links(
    checkout: Path,
    old_id: str,
    links: Sequence[BeadDraftLink],
    current_id: Callable[[str], str],
    *,
    operation_context: Any | None,
) -> set[str]:
    """Write again the Bob links of a bead that lost ``old_id`` when it was published.

    Another machine published a bead with that ID first, so sase renamed ours, but only
    in our bead's own events. A link that the other bead holds is left naming the bead
    that won the ID, and every reason keeps the old ID.

    It cannot fail the draft. Returns the linked beads that were not linked again.
    """
    from sase.bead.cli_common import bead_store_mutation

    if not links:
        return set()
    every = {link.target_id for link in links}
    linked: set[str] = set()
    try:
        with bead_store_mutation(
            cwd=checkout,
            no_push=True,
            mutation_origin="machine",
            operation_context=operation_context,
        ) as mutation:
            project = mutation.project
            for link in links:
                with suppress(Exception):
                    _drop_stale_link(project, old_id, link, current_id)
                    moved = replace(link, target=f"bead:{current_id(link.target_id)}")
                    ((_, outcome),) = _write_bob_links(
                        project, current_id(old_id), [moved]
                    )
                    if outcome in ("added", "kept"):
                        linked.add(link.target_id)
            mutation.commit(f"chore(beads): repair Bob links of {current_id(old_id)}")
            store_dir = Path(project.beads_dir)
        _publish(store_dir, current_id(old_id))
    except Exception:
        return every
    return every - linked


def _drop_stale_link(
    project: Any, old_id: str, link: BeadDraftLink, current_id: Callable[[str], str]
) -> None:
    """Remove what is left of ``link`` as it was written for ``old_id``.

    The bead that won the ID may have links of its own to the same bead, so only the
    bridge's origin and its exact words mark a stale one.
    """
    reason = link.reason(old_id)
    for holder, target_ref in (
        (current_id(old_id), link.target),
        (current_id(link.target_id), f"bead:{old_id}"),
    ):
        issue = _show_or_none(project, holder)
        for item in () if issue is None else issue.links:
            if (item.target_ref, item.origin, item.description) == (
                target_ref,
                "derived",
                reason,
            ):
                project.remove_link(holder, target_ref, relation=item.relation)


def _matching_beads(issues: Sequence[Any], external_ref: str) -> tuple[BeadRecord, ...]:
    return tuple(
        BeadRecord.of(issue) for issue in issues if issue.external_ref == external_ref
    )


def _evaluator_rows(issues: Sequence[Any]) -> list[dict[str, Any]]:
    from sase.bead.approved_launch import issue_to_evaluator_dict

    return [issue_to_evaluator_dict(issue) for issue in issues]


def _tree_rows(issues: Sequence[Any]) -> list[dict[str, Any]]:
    def wire(value: object) -> str | None:
        if value is None:
            return None
        return str(getattr(value, "value", value))

    return [
        {
            "id": str(issue.id),
            "issue_type": wire(getattr(issue, "issue_type", None)),
            "parent_id": wire(getattr(issue, "parent_id", None)),
            "status": wire(getattr(issue, "status", None)),
            "resolution": wire(getattr(issue, "resolution", None)),
            "created_at": wire(getattr(issue, "created_at", None)),
        }
        for issue in issues
    ]


def all_issues_in_store(checkout: Path) -> list[Any]:
    """Every sase issue in the store ``checkout`` resolves to; never writes."""
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(
        cwd=checkout, no_push=True, mutation_origin="machine"
    ) as mutation:
        return list(mutation.project.list_issues())


def bead_in_store(checkout: Path, bead_id: str) -> BeadRecord | None:
    """One bead by ID in the store ``checkout`` resolves to; never writes."""
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(
        cwd=checkout, no_push=True, mutation_origin="machine"
    ) as mutation:
        try:
            issue = mutation.project.show(bead_id)
        except KeyError:
            return None
        return BeadRecord.of(issue)


def named_bead_in_store(checkout: Path, bead_id: str) -> NamedBead | None:
    """One bead and its open blockers in the store ``checkout`` resolves to."""
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(
        cwd=checkout, no_push=True, mutation_origin="machine"
    ) as mutation:
        return _named_bead(partial(_show_or_none, mutation.project), bead_id)


def _named_bead(find: Callable[[str], Any | None], bead_id: str) -> NamedBead | None:
    issue = find(bead_id)
    if issue is None:
        return None
    record = BeadRecord.of(issue)
    # A blocker that is not in the store holds nothing up: sase says the same.
    waits_for = [found for item in record.dependencies if (found := find(item))]
    blockers = [BeadRecord.of(found) for found in waits_for]
    return NamedBead(record, tuple(item for item in blockers if not item.is_closed))


def redo_changes(
    found: NamedBead | None,
    redo: Mapping[str, str] | None,
    find: Callable[[str], BeadRecord | None],
) -> tuple[list[str], bool]:
    """Which runs this redo replaces, and whether one delivered the target.

    The ledger identifies the chain. Check the store's identity too, since a
    stale ID alone must never let us close someone else's run.
    """
    if not redo:
        return [], False
    prior = {
        bead_id: run
        for bead_id, ref in redo.items()
        if (run := find(bead_id)) is not None
        and run.task_type == BOB_TASK_TYPE
        and run.external_ref == ref
    }
    superseding = [key for key, run in prior.items() if not run.is_closed]
    if found is not None and found.record.closed_done:
        target = found.record
        delivered = prior.get(target.delivered_by or "")
        if (
            delivered is not None
            and delivered.closed_done
            and delivered.works_on is not None
            and delivered.works_on.bead_id == target.id
        ):
            return superseding, True
    return superseding, False


def attach_in_store(
    checkout: Path,
    beads_dir: Path,
    run_id: str,
    named: WorksOn | None,
    external_ref: str,
    *,
    redo: Mapping[str, str] | None = None,
    operation_context: Any | None = None,
) -> Refusal | None:
    """Publish our dependency, then decide from the store *as published*.

    The lease spans both reads. Even an existing edge needs a push, since we
    may have crashed just after committing it. On either read, finding our
    edge alongside a competitor means we must withdraw ours before waiting.
    """
    from sase.bead.cli_common import bead_store_mutation
    from sase.bead.sync import refresh_bead_store, verify_bead_store_published

    from bob_sase.for_bead import attach_refusal

    refresh_bead_store(beads_dir)
    # Removing #for on a redo only retires old runs. Publish against the
    # replacement run in that case, leaving its old target untouched.
    target = named.bead_id if named else run_id
    for after_push in (False, True):
        with bead_store_mutation(
            cwd=checkout,
            no_push=True,
            mutation_origin="machine",
            operation_context=operation_context,
        ) as mutation:
            store = mutation.project
            if Path(store.beads_dir).resolve() != beads_dir.resolve():
                raise SaseApiError("bead_store")
            run = BeadRecord.of(store.show(run_id))
            if (
                run.is_closed
                or run.task_type != BOB_TASK_TYPE
                or run.external_ref != external_ref
                or run.works_on != named
            ):
                raise SaseApiError("bead_attach")
            found = (
                _named_bead(partial(_show_or_none, store), target) if named else None
            )

            def earlier(bead_id: str, store: Any = store) -> BeadRecord | None:
                issue = _show_or_none(store, bead_id)
                return BeadRecord.of(issue) if issue is not None else None

            # After publication the old runs must really be closed and the
            # target open. Never excuse a new close or a competing dependency.
            superseding, reopening = redo_changes(
                found, None if after_push else redo, earlier
            )
            refusal = (
                attach_refusal(
                    found, named, run_id, superseding=superseding, reopening=reopening
                )
                if named
                else None
            )
            attached = named is None or (
                found is not None and run_id in found.record.dependencies
            )
            if refusal is not None:
                if attached:
                    store.remove_dependencies(target, [run_id])
                    mutation.commit(f"chore(beads): withdraw {run_id} from {target}")
                elif verify_bead_store_published(beads_dir).published:
                    return refusal
                # A crash may have committed the withdrawal without pushing.
            elif after_push:
                if not attached:
                    raise SaseApiError("bead_attach")
                return None
            elif not attached or superseding or reopening:
                # Block first, even when the last blocker is about to close.
                # Triage must never see the reopened task free between runs.
                if not attached:
                    store.add_dependency(target, run_id)
                if superseding:
                    store.close(
                        superseding,
                        resolution="superseded",
                        reason=f"superseded by {run_id}",
                        author=DRAFT_AUTHOR,
                        force=True,
                    )
                if reopening:
                    store.open(target, author=DRAFT_AUTHOR)
                    store.update(target, status=READY_STATUS)
                mutation.commit(
                    f"chore(beads): attach {run_id} to {target}"
                    if named
                    else f"chore(beads): supersede earlier runs with {run_id}"
                )
        published, current_id = _publish(beads_dir, target)
        if (
            not published
            or current_id(run_id) != run_id
            or current_id(target) != target
        ):
            raise SaseApiError("bead_attach_publish")
        if refusal is not None:
            return refusal
    raise AssertionError("attachment must settle on the second read")


def issues_in_store(checkout: Path) -> list[dict[str, Any]]:
    """Evaluator wire dicts for every issue in the store ``checkout`` resolves to."""
    return _evaluator_rows(all_issues_in_store(checkout))


def issue_tree_in_store(checkout: Path) -> list[dict[str, Any]]:
    """Structural issue facts needed to follow a delegated plan, without titles."""
    return _tree_rows(all_issues_in_store(checkout))


def withdrawal_target(request: Request, matches: Sequence[BeadRecord]) -> BeadRecord:
    """Check again under the mutation lock. Publication can recycle a local ID."""
    from bob_sase.preclaim import unused

    if (
        len(matches) != 1
        or not unused(request, matches[0])
        or (not request.withdrawn and request.bead_id not in (None, matches[0].id))
    ):
        raise SaseApiError("withdrawal_conflict")
    return matches[0]


def close_in_store(
    checkout: Path,
    bead_id: str,
    *,
    reason: str,
    withdrawal: Request | None = None,
    operation_context: Any | None = None,
) -> BeadRecord:
    """Cancel a bead. A withdrawal follows only the unique unused draft."""
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(
        cwd=checkout,
        no_push=True,
        mutation_origin="machine",
        operation_context=operation_context,
    ) as mutation:
        project = mutation.project
        if withdrawal is not None:
            record = withdrawal_target(
                withdrawal,
                _matching_beads(project.list_issues(), withdrawal.external_ref),
            )
            bead_id = record.id
        else:
            record = BeadRecord.of(project.show(bead_id))
            if record.is_closed:
                return record
        if not record.is_closed:
            (closed,) = project.close(
                [bead_id],
                reason=reason,
                resolution=CANCELED_RESOLUTION,
                author=DRAFT_AUTHOR,
            )
            record = BeadRecord.of(closed)
            mutation.commit(f"chore(beads): close bob bead {bead_id}")
        beads_dir = Path(project.beads_dir)
    published, _ = _publish(beads_dir, bead_id)
    if withdrawal is not None and not published:
        raise SaseApiError("withdrawal_unpublished")
    return record


def add_late_links_in_store(
    checkout: Path,
    bead_id: str,
    late: LateLinks,
    *,
    operation_context: Any | None = None,
) -> LateResult:
    """Add links, and at most one note, to a bead that was drafted earlier.

    Nothing already on the bead is changed. A note with the very same text is one that
    an interrupted check wrote, so it is not written twice.

    Every event carries the ``bridge`` origin: Bryan made the change, in Bob. An agent
    never has to read a new link, but it has to read a new note before it can finish.
    """
    from sase.bead.changes.origin import bead_event_origin
    from sase.bead.cli_common import bead_store_mutation

    with (
        bead_event_origin("bridge"),
        bead_store_mutation(
            cwd=checkout,
            no_push=True,
            mutation_origin="machine",
            operation_context=operation_context,
        ) as mutation,
    ):
        project = mutation.project
        issue = project.show(bead_id)
        links = _write_bob_links(project, bead_id, late.links)
        noted = any(_note_text(note) == late.note for note in issue.notes)
        added = failed = 0
        if late.note and not noted and not (late.before_run and _has_started(issue)):
            try:
                project.append_note(
                    bead_id,
                    late.note,
                    author=DRAFT_AUTHOR,
                    attachments=[dict(wire) for wire in late.attachments] or None,
                )
            except Exception:
                failed = 1
            else:
                noted, added = True, 1
        outcomes = [outcome for _, outcome in links]
        result = LateResult(
            linked=frozenset(
                target for target, outcome in links if outcome in ("added", "kept")
            ),
            noted=noted,
            links_added=outcomes.count("added"),
            notes_added=added,
            failed=failed + outcomes.count("failed"),
        )
        if not (result.links_added or result.notes_added):
            return result
        mutation.commit(f"chore(beads): add late Bob links to {bead_id}")
        beads_dir = Path(project.beads_dir)
    _publish(beads_dir, bead_id)
    return result


def update_task_in_store(
    checkout: Path,
    bead_id: str,
    update: TaskUpdate,
    *,
    operation_context: Any | None = None,
) -> TaskUpdated:
    """Give a bead its task's current text, and tell the agent at work once.

    Text, title, note, and files go into one commit. The new text has the ``host``
    origin, which reminds nobody. The note has ``bridge``, because Bryan made the
    change in Bob, and an agent has to read it before it can finish.

    It is safe to repeat after a crash at any point. The note is written before the
    text, so a bead that holds the text has the note too. A note that the caller does
    not know, with this very text, is therefore the one an interrupted call wrote.
    """
    from sase.bead.changes.origin import bead_event_origin
    from sase.bead.cli_common import bead_store_mutation

    message = f"chore(beads): update the Bob task of {bead_id}"
    with bead_store_mutation(
        cwd=checkout,
        no_push=True,
        mutation_origin="machine",
        operation_context=operation_context,
    ) as mutation:
        project = mutation.project
        issue = project.show(bead_id)
        record = BeadRecord.of(issue)
        on_bead = record.fields.get(BOB_TASK_FIELD)
        if (
            record.is_closed
            or record.return_record is not None
            or on_bead not in (update.replaces, update.text)
        ):
            return TaskUpdated()
        changed = on_bead != update.text
        if changed:
            wires = [dict(wire) for wire in update.attachments]
            origin: Literal["bridge", "host"] = "bridge"
            note = update.note
            if not (note and (update.launched or _has_started(issue))):
                names = "\n".join(f"@attachment:{wire['name']}" for wire in wires)
                origin, note = "host", f"{NEW_FILES_LEAD}\n\n{names}" if wires else ""
            if note and not any(
                _note_text(item) == note and str(item.id) not in update.known_notes
                for item in issue.notes
            ):
                with bead_event_origin(origin):
                    issue = project.append_note(
                        bead_id, note, author=DRAFT_AUTHOR, attachments=wires or None
                    )
            fields: dict[str, Any] = {
                "task_type_fields": {**record.fields, BOB_TASK_FIELD: update.text}
            }
            if update.title is not None and update.title != record.title:
                fields["title"] = update.title
            with bead_event_origin("host"):
                project.update(bead_id, **fields)
            mutation.commit(message)
        found = tuple(
            str(item.id)
            for item in issue.notes
            if _note_lead(item) == UPDATE_LEAD
            and str(item.id) not in update.known_notes
        )
        beads_dir = Path(project.beads_dir)
    published = _publish_note(
        checkout,
        beads_dir,
        bead_id,
        message,
        committed=changed,
        operation_context=operation_context,
    )
    return TaskUpdated(True, published, found)


def _publish_note(
    checkout: Path,
    beads_dir: Path,
    bead_id: str,
    message: str,
    *,
    committed: bool,
    operation_context: Any | None,
) -> bool:
    """Push what an agent has to read, and signal the agent. Whether it is out."""
    from sase.bead.changes.signals import publish_changes
    from sase.bead.cli_common import auto_commit_bead_store

    if not committed:
        # An interrupted call may have left its events without a commit.
        auto_commit_bead_store(
            message,
            cwd=checkout,
            push_after_commit=False,
            mutation_origin="machine",
            operation_context=operation_context,
        )
    published, _ = _publish(beads_dir, bead_id)
    if published:
        # Our push takes a path that can skip sase's own signal to the agent.
        publish_changes(beads_dir, [bead_id])
    return published


def remind_done_in_store(
    checkout: Path,
    bead_id: str,
    note: str,
    *,
    operation_context: Any | None = None,
) -> TaskUpdated:
    """Tell the agent of a bead, once, that its task was marked done.

    A bead gets one such note, so one that is there already is the one that an
    interrupted call wrote.
    """
    from sase.bead.changes.origin import bead_event_origin
    from sase.bead.cli_common import bead_store_mutation

    message = f"chore(beads): remind the agent of {bead_id}"
    with bead_store_mutation(
        cwd=checkout,
        no_push=True,
        mutation_origin="machine",
        operation_context=operation_context,
    ) as mutation:
        project = mutation.project
        issue = project.show(bead_id)
        record = BeadRecord.of(issue)
        if record.is_closed or record.return_record is not None:
            return TaskUpdated()
        found = [item for item in issue.notes if _note_lead(item) == DONE_LEAD]
        committed = not found
        if not found:
            with bead_event_origin("bridge"):
                issue = project.append_note(bead_id, note, author=DRAFT_AUTHOR)
            mutation.commit(message)
            found = [issue.notes[-1]]
        beads_dir = Path(project.beads_dir)
    published = _publish_note(
        checkout,
        beads_dir,
        bead_id,
        message,
        committed=committed,
        operation_context=operation_context,
    )
    return TaskUpdated(True, published, (str(found[0].id),))


def copy_notes_in_store(
    checkout: Path,
    bead_id: str,
    epic_id: str,
    note_ids: Sequence[str],
    *,
    known: Collection[str] = (),
    operation_context: Any | None = None,
) -> NotesCopied:
    """Put notes of ``bead_id`` on the epic that its plan became, in one commit.

    ``known`` are the copies that the caller has recorded. Any other note with the same
    text is one that an interrupted call wrote. A closed epic gets nothing.
    """
    from sase.bead.changes.origin import bead_event_origin
    from sase.bead.cli_common import bead_store_mutation

    message = f"chore(beads): tell {epic_id} what changed in the Bob task of {bead_id}"
    with bead_store_mutation(
        cwd=checkout,
        no_push=True,
        mutation_origin="machine",
        operation_context=operation_context,
    ) as mutation:
        project = mutation.project
        epic = project.show(epic_id)
        if BeadRecord.of(epic).is_closed:
            return NotesCopied()
        originals = {str(item.id): item for item in project.show(bead_id).notes}
        loose = [item for item in epic.notes if str(item.id) not in known]
        copies: dict[str, str] = {}
        committed = False
        for note_id in note_ids:
            original = originals.get(note_id)
            if original is None:
                continue
            text = note_for_epic(_note_text(original), bead_id)
            copy_ = next((item for item in loose if _note_text(item) == text), None)
            if copy_ is not None:
                loose.remove(copy_)
            else:
                with bead_event_origin("bridge"):
                    epic = project.append_note(
                        epic_id,
                        text,
                        author=DRAFT_AUTHOR,
                        attachments=_attachment_wires(original) or None,
                    )
                copy_, committed = epic.notes[-1], True
            copies[note_id] = str(copy_.id)
        if committed:
            mutation.commit(message)
        beads_dir = Path(project.beads_dir)
    published = _publish_note(
        checkout,
        beads_dir,
        epic_id,
        message,
        committed=committed,
        operation_context=operation_context,
    )
    return NotesCopied(published, copies)


def _attachment_wires(note: Any) -> list[dict[str, Any]]:
    """A note's files as another note takes them. The store has the bytes already."""
    return [
        {
            name: list(value) if isinstance(value, tuple) else value
            for name, value in vars(item).items()
            if value is not None
        }
        for item in getattr(note, "attachments", ()) or ()
    ]


#: The agents of one bead that have to read a note, and those that started with it.
NoteDeliveries = Callable[
    [str, Path, Collection[str]], Iterator[tuple[str, list[Any], list[str]]]
]


def _note_deliveries() -> NoteDeliveries | None:
    """How this sase tells which owners have a note. ``None`` when it cannot."""
    try:
        from sase.bead.changes.followers import bead_readers
    except ImportError:
        pass
    else:
        return partial(_owner_deliveries, bead_readers)
    try:
        # An older sase does not tell owners from followers, or lists only owners.
        from sase.bead.changes.followers import bead_followers
    except ImportError:
        return None
    return partial(_all_deliveries, bead_followers)


def _owner_deliveries(
    read: Callable[[str], Any], bead_id: str, beads_dir: Path, note_ids: Collection[str]
) -> Iterator[tuple[str, list[Any], list[str]]]:
    readers = read(bead_id)
    owners = {name for name, record in readers.records if record.role == "owner"}
    for note_id, found in readers.deliveries(beads_dir, note_ids).items():
        yield (
            note_id,
            [agent for agent in found.agents if agent.role == "owner"],
            [name for name in found.started_with if name in owners],
        )


def _all_deliveries(
    read: Callable[[str], Any], bead_id: str, beads_dir: Path, note_ids: Collection[str]
) -> Iterator[tuple[str, list[Any], list[str]]]:
    for note_id, found in read(bead_id).deliveries(beads_dir, note_ids).items():
        yield note_id, list(found.agents), list(found.started_with)


def note_reads_in_store(beads_dir: Path, notes: NotesByBead) -> dict[str, NoteRead]:
    """Which notes have been read, by the agents that own the bead on this machine.

    A helper in a swarm neither makes a note read nor holds that back. An agent that
    began to finish before a note came never sees it. The note is read once another
    agent has it, for instance the coder that follows a planner.
    """
    deliveries = _note_deliveries()
    if deliveries is None:
        raise SaseApiError("bead_note_reads")
    found: dict[str, NoteRead] = {}
    for bead_id, note_ids in notes.items():
        for note_id, agents, started_with in deliveries(bead_id, beads_dir, note_ids):
            waiting = [agent for agent in agents if agent.step != "too_late"]
            found[note_id] = NoteRead(
                read=all(agent.step == "read" for agent in waiting)
                and bool(waiting or started_with),
                at=max(
                    filter(None, (_instant(a.read_at) for a in waiting)), default=None
                ),
            )
    return found


def followers_of(
    issue: Any, beads_dir: Path | None = None
) -> tuple[FollowerRecord, ...]:
    """What each follower of ``issue`` did, or does now, in launch order.

    sase's own view logs what it cannot read and lists nobody. Here that raises, so a
    failed look never passes for a bead without followers.
    """
    from sase.bead.changes.followers import bead_readers, first_try
    from sase.bead.changes.session import change_session_name
    from sase.bead.followers import bead_owner_name, load_followers

    roles = {name: record.role for name, record in bead_readers(issue.id).records}
    for saved in getattr(issue, "contributions", None) or ():
        roles.setdefault(change_session_name(saved.agent), "follower")
    # A follower that took the bead over, or whose retry did, is its owner now.
    owners = {first_try(name, roles) for name, role in roles.items() if role == "owner"}
    # SASE also saves what the owner of a standing task's run did. Its own record can
    # be on another machine, or gone.
    if owner := bead_owner_name(issue):
        owners.add(first_try(owner, roles))
    if all(first_try(name, roles) in owners for name in roles):
        return ()
    rows = load_followers(issue, None, beads_dir=beads_dir).followers
    if not rows:
        raise SaseApiError("bead_followers")
    return tuple(
        FollowerRecord(
            name=str(row.name),
            state=str(row.state),
            model=_optional_text(row.model),
            started_at=_optional_text(row.started_at),
            finished_at=_optional_text(row.finished_at),
            tries=int(row.tries),
            summary=_optional_text(row.summary),
            refs=tuple(map(str, row.refs)),
            more_refs=int(row.more_refs),
        )
        for row in rows
    )


def _instant(text: str | None) -> datetime | None:
    """An RFC 3339 instant from sase; ``None`` when there is none to use."""
    try:
        at = datetime.fromisoformat(text) if text else None
    except ValueError:
        return None
    return None if at is None or at.utcoffset() is None else at


def _has_started(issue: Any) -> bool:
    """An agent works on this bead, or did: a launch claims it before the agent runs."""
    return BeadRecord.of(issue).status in {"in_progress", "closed"}


def assign_in_progress_in_store(
    checkout: Path,
    bead_id: str,
    *,
    assignee: str,
    operation_context: Any | None = None,
) -> BeadRecord:
    """Assign a fresh Bob draft to the running worker without launching it."""
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(
        cwd=checkout,
        no_push=True,
        mutation_origin="machine",
        operation_context=operation_context,
    ) as mutation:
        project = mutation.project
        record = BeadRecord.of(project.show(bead_id))
        if record.task_type != BOB_TASK_TYPE or not assignee.strip():
            raise SaseApiError("bead_assign")
        if record.in_progress and record.assignee == assignee:
            return record
        if record.status != "open" or record.assignee not in (None, assignee):
            raise SaseApiError("bead_assign")
        record = BeadRecord.of(
            project.update(bead_id, status="in_progress", assignee=assignee)
        )
        mutation.commit(f"chore(beads): assign bob bead {bead_id}")
        beads_dir = Path(project.beads_dir)
    _publish(beads_dir, bead_id)
    return record


def complete_verified_research_in_store(
    checkout: Path,
    bead_id: str,
    *,
    canonical_ref: str,
    canonical_label: str,
    operation_context: Any | None = None,
) -> BeadRecord:
    """Add the verified publisher's evidence to the lead's return and close.

    A question bead still waiting for its answer gets the evidence but stays
    open, because sase would refuse the close.
    """
    from sase.bead.cli_common import bead_store_mutation

    from bob_sase.enforcement import (
        is_canonical_research_label,
        is_explicit_artifact_ref,
    )

    with bead_store_mutation(
        cwd=checkout,
        no_push=True,
        mutation_origin="machine",
        operation_context=operation_context,
    ) as mutation:
        project = mutation.project
        record = BeadRecord.of(project.show(bead_id))
        returned = record.return_record
        if (
            record.task_type != BOB_TASK_TYPE
            or not record.in_progress
            or returned is None
            or returned.outcome != "done"
            or not is_explicit_artifact_ref(canonical_ref)
            or not is_canonical_research_label(canonical_label)
        ):
            raise SaseApiError("bead_complete_research")
        evidence = list(returned.evidence)
        for item in (canonical_ref, canonical_label):
            if item not in evidence:
                evidence.append(item)
        project.record_return(
            bead_id,
            outcome=returned.outcome,
            summary=returned.summary,
            verify=returned.verify,
            evidence=evidence,
        )
        if record.held_for_answer:
            record = BeadRecord.of(project.show(bead_id))
            mutation.commit(f"chore(beads): cite bob research {bead_id}")
        else:
            (closed,) = project.close(
                [bead_id],
                reason="Verified canonical research report",
                resolution="done",
                author=DRAFT_AUTHOR,
            )
            record = BeadRecord.of(closed)
            mutation.commit(f"chore(beads): complete bob research {bead_id}")
        beads_dir = Path(project.beads_dir)
    _publish(beads_dir, bead_id)
    return record


def ready_in_store(
    checkout: Path, bead_id: str, *, operation_context: Any | None = None
) -> BeadRecord:
    """Move an ``open`` bead to ``ready`` (TaskTriage); any other is left as is."""
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(
        cwd=checkout,
        no_push=True,
        mutation_origin="machine",
        operation_context=operation_context,
    ) as mutation:
        project = mutation.project
        record = BeadRecord.of(project.show(bead_id))
        if record.status != "open":
            return record
        record = BeadRecord.of(project.update(bead_id, status=READY_STATUS))
        mutation.commit(f"chore(beads): hand bob bead {bead_id} to triage")
        beads_dir = Path(project.beads_dir)
    _publish(beads_dir, bead_id)
    return record


def _in_project_store(
    operation: str,
    project: str,
    act: Callable[[Path], Any],
    *,
    open_store: StoreOpener,
) -> Any:
    """Read from the project's store.

    Never write here: this drops the context of the store's lease, and without that SASE
    refuses the commit. A write goes through :meth:`SaseBeads._changing`.
    """
    try:
        with open_store(project) as (checkout, _beads_dir, _context):
            return act(checkout)
    except SaseApiError:
        raise
    except Exception as exc:
        raise SaseApiError(operation, exc) from exc


def _publish(beads_dir: Path, bead_id: str) -> tuple[bool, Callable[[str], str]]:
    """Push the just-committed change to ``bead_id``.

    Returns whether it reached the remote, and a function from the ID a bead had before
    the push to its ID after it. sase renames a new bead whose ID another machine
    published first.
    """
    from sase.bead.relocation import resolve_created_bead_id
    from sase.bead.sync import publish_bead_claim

    outcome = publish_bead_claim(beads_dir, bead_id, DRAFT_AUTHOR)
    published = bool(outcome.pushed or outcome.skipped_no_remote)
    relocations = getattr(outcome, "bead_relocations", ())
    return published, lambda old_id: resolve_created_bead_id(old_id, relocations)


def _schedule_convergence(project: str) -> None:
    from sase.bead.background_store import schedule_beads_sidecar_convergence

    schedule_beads_sidecar_convergence(project)


def _field_problems(fields: Mapping[str, str]) -> list[tuple[str, str]]:
    try:
        return bob_field_problems(fields)
    except Exception as exc:
        raise SaseApiError("bead_fields", exc) from exc


# --------------------------------------------------------------------------- #
# One run's reads
# --------------------------------------------------------------------------- #

#: What a run counts, in summary order.
STORES_OPENED: Final = "stores_opened"
STORES_FAILED: Final = "stores_failed"
INDEX_READS: Final = "index_reads"
READ_COUNT_KEYS: Final = (STORES_OPENED, STORES_FAILED, INDEX_READS)


@dataclass(frozen=True)
class SeenAgent:
    """What one index read says about one agent name."""

    lookup: AgentLookup
    completion: HostCompletionRecord | None = None


#: Names the agents, the research clans, and the beads with a task swarm that a run is
#: going to look up.
AgentsToRead = Callable[[], tuple[Iterable[str], Iterable[str], Iterable[str]]]
#: The notes of one project whose readers a run is going to look up.
NotesToRead = Callable[[str], NotesByBead]


def _target_cancels(issues: Sequence[Any], beads_dir: Path) -> set[str]:
    """Ask core once about canceled targets while the project's lease is held.

    A canceled resolution alone says nothing about who canceled it or whether
    they chose to keep the agents. Only live runs can need this check.
    """
    targets = {
        named.bead_id
        for issue in issues
        if (named := _works_on(getattr(issue, "works_on", None))) is not None
        and _enum_text(issue.status) != "closed"
    }
    if not targets:
        return set()
    candidates = [
        issue.id
        for issue in issues
        if issue.id in targets
        and _enum_text(getattr(issue, "resolution", None)) == CANCELED_RESOLUTION
    ]
    if not candidates:
        return set()
    from sase.agent.bead_cancel import covering_close_events

    return set(covering_close_events(beads_dir, candidates))


class RunReads:
    """What one run has read from sase, shared by every stage of that run.

    Opening a project's bead store leases a workspace and fetches from its remote, and
    one read of the agent index costs the same for one agent as for twenty. So a run
    opens each store once, keeps its beads in memory, and reads all its agents together.

    A run makes its own instance and drops it at the end: nothing here is refreshed, and
    another run must never see it. The ``for_run`` method of each sase client returns a
    copy that reads through one of these. A write through such a copy forgets what was
    read for that project, so the next read opens its store again.
    """

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self._issues: dict[str, list[Any] | Exception] = {}
        self._target_cancels: dict[str, set[str]] = {}
        self._agents: dict[str, SeenAgent] = {}
        self._clans: dict[str, ResearchClanRecord | None] = {}
        self._swarms: dict[str, TaskSwarmRecord | None] = {}
        #: Agents and swarms that were read once and have to be read again.
        self._stale_agents: set[str] = set()
        self._stale_swarms: set[str] = set()
        self._to_read: AgentsToRead | None = None
        self._notes_to_read: NotesToRead | None = None
        self._note_reads: dict[str, dict[str, NoteRead]] = {}
        self._restless: set[str] = set()

    @property
    def restless(self) -> frozenset[str]:
        """Why the next tick may not rest after this run (:mod:`bob_sase.rest`).

        An agent at work or waiting for somebody, an answer that nobody could give, or
        a stage that left something for later. These are codes, never names, and they
        stay when the run forgets what it had read.
        """
        return frozenset(self._restless)

    def keep_awake(self, why: str) -> None:
        """Say that the next tick has to be a full one, for the reason code ``why``."""
        self._restless.add(why)

    def counted(self, open_store: StoreOpener) -> StoreOpener:
        """``open_store``, with every opening added to the run's counts."""

        def opened(project: str) -> AbstractContextManager[tuple[Path, Path, Any]]:
            self.counts[STORES_OPENED] += 1
            return open_store(project)

        return opened

    def issues(self, project: str, open_store: StoreOpener) -> list[Any]:
        """Every issue of ``project``, from the one time this run opens its store.

        A store that fails to open fails for its own project only, and is not tried
        again in this run.
        """
        held = self._issues.get(project)
        if held is None:
            try:
                with open_store(project) as (checkout, beads_dir, _context):
                    held = all_issues_in_store(checkout)
                    self._note_reads[project] = self._read_notes(project, beads_dir)
                    self._target_cancels[project] = _target_cancels(held, beads_dir)
            except Exception as exc:
                self.counts[STORES_FAILED] += 1
                held = exc
            self._issues[project] = held
        if isinstance(held, Exception):
            raise held
        return held

    def forget_beads(self, project: str) -> None:
        """Read ``project`` again the next time: its store changed, or may have."""
        self._issues.pop(project, None)
        self._target_cancels.pop(project, None)
        self._note_reads.pop(project, None)

    def approved_plan_refs(
        self,
        project: str,
        bead_id: str,
        *,
        open_store: StoreOpener | None = None,
        prior: RunReads | None = None,
    ) -> tuple[str, ...]:
        """Only the task's stored approval links, in stable reference order.

        Manual links and the older rule linking an epic to its own plan can also
        say "implements". The approval rule has its own exact reason.
        """
        try:
            # Use preflight's snapshot when available. An optional lookup that
            # fails must never cache that failure for a later required read.
            reads = prior if prior and project in prior._issues else self
            issues = reads.issues(project, open_store or machine_store)
            issue = next((item for item in issues if item.id == bead_id), None)
            if issue is None or _enum_text(issue.issue_type) != "task":
                return ()
            refs = {
                link.target_ref
                for link in issue.links
                if link.relation == "implements"
                and link.direction == "in"
                and link.origin == "derived"
                and link.description == "approved plan for this task"
                and re.fullmatch(r"plan:[0-9]{6}/[\w.-]+\.md", link.target_ref)
            }
            return tuple(sorted(refs))
        except Exception as exc:
            raise SaseApiError("approved_plan_refs", exc) from exc

    def target_canceled(self, project: str, bead_id: str) -> bool:
        """Whether a person's cancel covers the target of a run we just read."""
        return bead_id in self._target_cancels.get(project, ())

    def read_notes_along(self, notes_to_read: NotesToRead) -> None:
        """Set the notes whose readers are looked up whenever a store is open anyway.

        A note that is missing here costs one more opening, never a wrong answer.
        """
        self._notes_to_read = notes_to_read

    def _read_notes(self, project: str, beads_dir: Path) -> dict[str, NoteRead]:
        """What can be told now. One bead that is gone does not hide the others."""
        found: dict[str, NoteRead] = {}
        with suppress(Exception):
            notes = {} if self._notes_to_read is None else self._notes_to_read(project)
            for bead_id, note_ids in notes.items():
                with suppress(Exception):
                    found |= note_reads_in_store(beads_dir, {bead_id: note_ids})
        return found

    def note_reads(self, project: str) -> Mapping[str, NoteRead]:
        """What the last opening of the project's store found out about notes."""
        return self._note_reads.get(project, {})

    def forget_agent(self, name: str) -> None:
        """Look ``name`` up again the next time.

        The next read of the index takes along everything forgotten so far, because it
        costs the same for one agent as for all of them. So what ``name`` says then can
        be as old as that read: forget it right before a decision that is hard to undo.
        """
        name = name.strip()
        if name in self._agents:
            del self._agents[name]
            self._stale_agents.add(name)

    def forget_swarm(self, bead_id: str) -> None:
        """Look the swarm of ``bead_id`` up again, as :meth:`forget_agent` does."""
        bead_id = bead_id.strip()
        if bead_id in self._swarms:  # also one that did not exist
            del self._swarms[bead_id]
            self._stale_swarms.add(bead_id)

    def read_together(self, to_read: AgentsToRead) -> None:
        """Set the agents that the first lookup of the run reads along with its own.

        A name that is missing here costs one more read, never a wrong answer.
        """
        self._to_read = to_read

    def read_ahead(self) -> None:
        """Read those agents now instead of at the first lookup."""
        if self._to_read is not None:
            self._observe()

    def agent(self, name: str) -> SeenAgent | None:
        """One agent, or ``None`` when this sase can only look up one at a time."""
        name = name.strip()
        if name not in self._agents and not self._observe(names=(name,)):
            return None
        return self._agents[name]

    def clan(self, clan: str) -> tuple[ResearchClanRecord | None] | None:
        """One research clan (which may not exist), or ``None`` as for :meth:`agent`."""
        clan = clan.strip()
        if clan not in self._clans and not self._observe(clans=(clan,)):
            return None
        return (self._clans[clan],)

    def swarm(self, bead_id: str) -> tuple[TaskSwarmRecord | None] | None:
        """The task swarm of one bead, as :meth:`clan` answers for a clan."""
        bead_id = bead_id.strip()
        if bead_id not in self._swarms and not self._observe(swarms=(bead_id,)):
            return None
        return (self._swarms[bead_id],)

    def _observe(
        self,
        *,
        names: Sequence[str] = (),
        clans: Sequence[str] = (),
        swarms: Sequence[str] = (),
    ) -> bool:
        try:
            from sase.agent.host_completion import observe
        except ImportError:
            self.keep_awake("no_observe")
            return False
        to_read, self._to_read = self._to_read, None
        more_names: Iterable[str] = ()
        more_clans: Iterable[str] = ()
        more_swarms: Iterable[str] = ()
        if to_read is not None:
            with suppress(Exception):  # only a saving: this name is still read
                more_names, more_clans, more_swarms = to_read()
        more_names = (*more_names, *self._stale_agents)
        more_swarms = (*more_swarms, *self._stale_swarms)
        self._stale_agents.clear()
        self._stale_swarms.clear()
        wanted = {name.strip() for name in (*names, *more_names)} - set(self._agents)
        research = {clan.strip() for clan in (*clans, *more_clans)} - set(self._clans)
        beads = {bead.strip() for bead in (*swarms, *more_swarms)} - set(self._swarms)
        if beads and not task_swarm_lookup_present():
            self._swarms.update(dict.fromkeys(beads))
            beads = set()
        if not wanted and not research and not beads:
            return True
        self.counts[INDEX_READS] += 1
        # An older sase does not take the argument.
        of_swarms = {"swarms": sorted(beads)} if beads else {}
        try:
            found = observe(sorted(wanted), clans=sorted(research), **of_swarms)
        except Exception:  # an unreadable index proves nothing about anyone
            for name in wanted:
                self._agents[name] = SeenAgent(
                    AgentLookup(unavailable=True), HostCompletionRecord("unknown")
                )
            for clan in research:
                self._clans[clan] = _unknown_clan(clan)
            for bead_id in beads:
                self._swarms[bead_id] = TaskSwarmRecord(bead_id)
            self.keep_awake("agent_unavailable")
            return True
        for name in wanted:
            seen = found.agents.get(name)
            self._agents[name] = (
                SeenAgent(AgentLookup()) if seen is None else _copy_observation(seen)
            )
            self._note_work(self._agents[name].lookup, self._agents[name].completion)
        for clan in research:
            seen_clan = _copy_research_clan(clan, found.clans.get(clan))
            self._clans[clan] = seen_clan
            if seen_clan is not None:
                for member in (
                    seen_clan.lead,
                    seen_clan.linker,
                    *seen_clan.researchers.values(),
                ):
                    self._note_work(AgentLookup(), member)
        for bead_id in beads:
            swarm = _copy_task_swarm(bead_id, found.swarms.get(bead_id))
            self._swarms[bead_id] = swarm
            if swarm is None:
                continue
            if swarm.unreadable:
                self.keep_awake("agent_unavailable")
            for each in swarm.members.values():
                self._note_work(AgentLookup(), each.completion)
        return True

    def _note_work(
        self, lookup: AgentLookup, completion: HostCompletionRecord | None
    ) -> None:
        """Remember an agent that works, waits, or could not be looked up.

        A proven miss is neither, and so is a dead agent of which the host only says
        ``unknown``.
        """
        if lookup.unavailable:
            self.keep_awake("agent_unavailable")
        if lookup.live_count > 0 or lookup.waiting:
            self.keep_awake("agent_at_work")
        if completion is not None and (
            completion.waiting
            or completion.verdict in ("running", "needs_you")
            or completion.recovery in ("pending", "active")
        ):
            self.keep_awake("agent_at_work")


def _copy_observation(seen: Any) -> SeenAgent:
    from sase.agent.host_completion import HostCompletion

    completion = seen.completion
    return SeenAgent(
        lookup=(
            AgentLookup(unavailable=True)
            if seen.unavailable
            else _agent_lookup(seen.agent, alive=lambda _artifacts: bool(seen.alive))
        ),
        completion=(
            None
            if completion is None
            else _copy_host_completion(completion, HostCompletion)
        ),
    )


class SaseBeads:
    """:class:`Beads` over the installed sase.

    Each call opens the project's store. :meth:`for_run` returns a copy whose reads
    share one opening per project.
    """

    def __init__(self, *, open_store: StoreOpener = machine_store) -> None:
        self._open_store = open_store
        self._reads: RunReads | None = None

    def for_run(self, reads: RunReads) -> SaseBeads:
        """These beads for one run: see :class:`RunReads`."""
        scoped = copy(self)
        scoped._reads = reads
        scoped._open_store = reads.counted(self._open_store)
        return scoped

    def plan_reader(self) -> Callable[[str, str], tuple[str, ...]]:
        """Reuse the dispatch store and its preflight read for linked tasks."""
        return partial(
            RunReads().approved_plan_refs,
            open_store=self._open_store,
            prior=self._reads,
        )

    def _run_issues(self, operation: str, project: str) -> list[Any] | None:
        """The run's copy of the project's issues; ``None`` outside a run."""
        if self._reads is None:
            return None
        try:
            return self._reads.issues(project, self._open_store)
        except SaseApiError:
            raise
        except Exception as exc:
            raise SaseApiError(operation, exc) from exc

    @contextmanager
    def _writing(self, project: str) -> Iterator[None]:
        """Forget what the run read of ``project``, even when the write fails."""
        try:
            yield
        finally:
            if self._reads is not None:
                self._reads.forget_beads(project)

    def draft(
        self, project: str, external_ref: str, draft: BeadDraft | None
    ) -> DraftResult:
        if draft is None:
            issues = self._run_issues("bead_draft", project)
            if issues is not None:
                return DraftResult(matches=_matching_beads(issues, external_ref))
            return draft_bead(project, external_ref, None, open_store=self._open_store)
        with self._writing(project):
            return draft_bead(project, external_ref, draft, open_store=self._open_store)

    def bead(
        self, project: str, bead_id: str, *, fresh: bool = False
    ) -> BeadRecord | None:
        if fresh:
            # Launch must see intervening closes and removed dependencies, even
            # if other stages already read this project earlier in the tick.
            try:
                from sase.bead.sync import refresh_bead_store

                with self._open_store(project) as (checkout, directory, _):
                    refresh_bead_store(directory)
                    return bead_in_store(checkout, bead_id)
            except Exception as exc:
                raise SaseApiError("bead_show", exc) from exc
        issues = self._run_issues("bead_show", project)
        if issues is not None:
            return next(
                (BeadRecord.of(issue) for issue in issues if issue.id == bead_id), None
            )
        found: BeadRecord | None = _in_project_store(
            "bead_show",
            project,
            lambda checkout: bead_in_store(checkout, bead_id),
            open_store=self._open_store,
        )
        return found

    def named_bead(self, project: str, bead_id: str) -> NamedBead | None:
        issues = self._run_issues("bead_named", project)
        if issues is not None:
            return _named_bead({str(item.id): item for item in issues}.get, bead_id)
        found: NamedBead | None = _in_project_store(
            "bead_named",
            project,
            lambda checkout: named_bead_in_store(checkout, bead_id),
            open_store=self._open_store,
        )
        return found

    def confirm_run(self, project: str, run: BeadRecord) -> str:
        """Recover a draft committed just before a crash, possibly still local.

        Publish *before* freezing its ID in the ledger. Publication can rename it.
        """
        try:
            with (
                self._writing(project),
                self._open_store(project) as (checkout, directory, _),
            ):
                published, current_id = _publish(directory, run.id)
                if published:
                    stored = bead_in_store(checkout, current_id(run.id))
                    if (
                        stored is not None
                        and stored.external_ref == run.external_ref
                        and stored.works_on == run.works_on
                    ):
                        return stored.id
        except Exception as exc:
            raise SaseApiError("bead_confirm", exc) from exc
        raise SaseApiError("bead_confirm")

    def attach(
        self,
        project: str,
        run_id: str,
        named: WorksOn | None,
        external_ref: str,
        *,
        redo: Mapping[str, str] | None = None,
    ) -> Refusal | None:
        try:
            with (
                self._writing(project),
                self._open_store(project) as (checkout, directory, context),
            ):
                refusal = attach_in_store(
                    checkout,
                    directory,
                    run_id,
                    named,
                    external_ref,
                    redo=redo,
                    operation_context=context,
                )
        except SaseApiError:
            raise
        except Exception as exc:
            raise SaseApiError("bead_attach", exc) from exc
        _schedule_convergence(project)
        return refusal

    def issues(self, project: str) -> list[dict[str, Any]]:
        issues = self._run_issues("bead_list", project)
        if issues is not None:
            return _evaluator_rows(issues)
        listed: list[dict[str, Any]] = _in_project_store(
            "bead_list",
            project,
            issues_in_store,
            open_store=self._open_store,
        )
        return listed

    def issue_tree(self, project: str) -> list[dict[str, Any]]:
        """Read issue hierarchy and lifecycle facts; never return task text."""
        issues = self._run_issues("bead_issue_tree", project)
        if issues is not None:
            return _tree_rows(issues)
        listed: list[dict[str, Any]] = _in_project_store(
            "bead_issue_tree",
            project,
            issue_tree_in_store,
            open_store=self._open_store,
        )
        return listed

    def close(
        self,
        project: str,
        bead_id: str,
        *,
        reason: str,
        withdrawal: Request | None = None,
    ) -> BeadRecord:
        closed = self._changing(
            "bead_close",
            project,
            lambda checkout, context: close_in_store(
                checkout,
                bead_id,
                reason=reason,
                withdrawal=withdrawal,
                operation_context=context,
            ),
        )
        _schedule_convergence(project)
        return closed

    def commit_canceled_draft(self, project: str, request: Request) -> None:
        self._changing(
            "bead_commit_cancel",
            project,
            lambda checkout, context: commit_canceled_draft_in_store(
                checkout, request, operation_context=context
            ),
        )

    def assign_in_progress(
        self, project: str, bead_id: str, *, assignee: str
    ) -> BeadRecord:
        assigned = self._changing(
            "bead_assign",
            project,
            lambda checkout, context: assign_in_progress_in_store(
                checkout, bead_id, assignee=assignee, operation_context=context
            ),
        )
        _schedule_convergence(project)
        return assigned

    def complete_verified_research(
        self, project: str, bead_id: str, *, canonical_ref: str, canonical_label: str
    ) -> BeadRecord:
        completed = self._changing(
            "bead_complete_research",
            project,
            lambda checkout, context: complete_verified_research_in_store(
                checkout,
                bead_id,
                canonical_ref=canonical_ref,
                canonical_label=canonical_label,
                operation_context=context,
            ),
        )
        _schedule_convergence(project)
        return completed

    def hand_to_triage(self, project: str, bead_id: str) -> BeadRecord:
        """Move the bead to ``ready``; the hint lets TaskTriage's checkout see it."""
        ready = self._changing(
            "bead_ready",
            project,
            lambda checkout, context: ready_in_store(
                checkout, bead_id, operation_context=context
            ),
        )
        _schedule_convergence(project)
        return ready

    def add_late_links(self, project: str, bead_id: str, late: LateLinks) -> LateResult:
        # Not ``_changing``: a check that found nothing new keeps the run's reads.
        wrote = True  # until it says otherwise: a failure may have written
        try:
            with self._open_store(project) as (checkout, _beads_dir, context):
                result = add_late_links_in_store(
                    checkout, bead_id, late, operation_context=context
                )
            wrote = bool(result.links_added or result.notes_added)
        except SaseApiError:
            raise
        except Exception as exc:
            raise SaseApiError("bead_late_links", exc) from exc
        finally:
            if wrote and self._reads is not None:
                self._reads.forget_beads(project)
        if wrote:
            _schedule_convergence(project)
        return result

    def update_task(
        self, project: str, bead_id: str, update: TaskUpdate
    ) -> TaskUpdated:
        result = self._changing(
            "bead_update_task",
            project,
            lambda checkout, context: update_task_in_store(
                checkout, bead_id, update, operation_context=context
            ),
        )
        if result.current:
            _schedule_convergence(project)
        return result

    def remind_done(self, project: str, bead_id: str, note: str) -> TaskUpdated:
        result = self._changing(
            "bead_remind_done",
            project,
            lambda checkout, context: remind_done_in_store(
                checkout, bead_id, note, operation_context=context
            ),
        )
        if result.current:
            _schedule_convergence(project)
        return result

    def copy_notes(
        self,
        project: str,
        bead_id: str,
        epic_id: str,
        note_ids: Sequence[str],
        *,
        known: Collection[str] = (),
    ) -> NotesCopied:
        result = self._changing(
            "bead_copy_notes",
            project,
            lambda checkout, context: copy_notes_in_store(
                checkout,
                bead_id,
                epic_id,
                note_ids,
                known=known,
                operation_context=context,
            ),
        )
        if result.copies:
            _schedule_convergence(project)
        return result

    def note_reads(self, project: str, notes: NotesByBead) -> dict[str, NoteRead]:
        """Which of these notes have been read; raises when that cannot be known."""
        wanted = {note_id for note_ids in notes.values() for note_id in note_ids}
        try:
            if self._reads is not None:
                self._reads.issues(project, self._open_store)
                found = self._reads.note_reads(project)
                if wanted <= found.keys():
                    return {note_id: found[note_id] for note_id in wanted}
            with self._open_store(project) as (_checkout, beads_dir, _context):
                return note_reads_in_store(beads_dir, notes)
        except SaseApiError:
            raise
        except Exception as exc:
            raise SaseApiError("bead_note_reads", exc) from exc

    def followers(self, project: str, bead_id: str) -> tuple[FollowerRecord, ...]:
        """The followers of a bead. Nobody, when this sase does not know of any."""
        if not contributions_available():
            return ()
        try:
            issues = self._run_issues("bead_followers", project)
            if issues is not None:
                issue = next((item for item in issues if item.id == bead_id), None)
                return () if issue is None else followers_of(issue)
            with self._open_store(project) as (checkout, beads_dir, _context):
                issue = next(
                    (
                        item
                        for item in all_issues_in_store(checkout)
                        if item.id == bead_id
                    ),
                    None,
                )
                return () if issue is None else followers_of(issue, beads_dir)
        except SaseApiError:
            raise
        except Exception as exc:
            raise SaseApiError("bead_followers", exc) from exc

    def _changing[Result](
        self, operation: str, project: str, change: Callable[[Path, Any], Result]
    ) -> Result:
        """Make one change to the project's store, in the context it was opened in."""
        try:
            with (
                self._writing(project),
                self._open_store(project) as (checkout, _beads_dir, context),
            ):
                return change(checkout, context)
        except SaseApiError:
            raise
        except Exception as exc:
            raise SaseApiError(operation, exc) from exc


# --------------------------------------------------------------------------- #
# Canceled beads
# --------------------------------------------------------------------------- #


class LocalBeads:
    """Beads as this machine's own copy of each store has them.

    The previews read these. That leases no workspace and fetches nothing, so a bead
    that another machine just made can still be missing.
    """

    def named_bead(self, project: str, bead_id: str) -> NamedBead | None:
        try:
            from sase.bead.store_locator import (
                canonical_beads_dir_for_project,
                open_bead_project_for_beads_dir,
            )

            beads_dir = canonical_beads_dir_for_project(project)
            if beads_dir is None:
                raise FileNotFoundError("no local bead store")
            with open_bead_project_for_beads_dir(beads_dir) as store:
                return _named_bead(partial(_show_or_none, store), bead_id)
        except Exception as exc:
            raise SaseApiError("bead_named", exc) from exc


# --------------------------------------------------------------------------- #
# The bead that a ``sase`` block names
# --------------------------------------------------------------------------- #


def bead_attach_available() -> bool:
    """Older cores silently ignore an unknown create key. Ask before drafting."""
    try:
        from sase.core.bead_mutation_facade import bead_create_supports_works_on

        return bool(bead_create_supports_works_on())
    except Exception:
        return False


def _works_on_requirement(named: WorksOn | None) -> dict[str, Any]:
    if named is None:
        return {}
    from sase.bead.model import BeadWorksOn

    return {"works_on": BeadWorksOn(bead_id=named.bead_id, close=named.close)}


def bead_prefix(bead_id: str) -> str | None:
    """The prefix of a full bead ID, or ``None`` when it is not a full one."""
    try:
        from sase.bead.cross_project import bead_id_prefix

        return bead_id_prefix(bead_id)
    except Exception as exc:
        raise SaseApiError("bead_id_prefix", exc) from exc


def bead_project_keys(bead_id: str) -> frozenset[str]:
    """The keys of the enabled projects whose beads can have this ID.

    The prefix decides, whether or not the bead exists. It is a store's own prefix or
    one of its project's names. When several projects claim it, the stores that have the
    bead win.
    """
    try:
        from sase.bead.cross_project import (
            bead_id_prefix,
            enabled_project_store_snapshots,
            route_full_id_with_snapshots,
        )

        prefix = bead_id_prefix(bead_id)
        if prefix is None:
            return frozenset()
        claims = [
            snapshot
            for snapshot in enabled_project_store_snapshots()
            if snapshot.claims_prefix(prefix)
        ]
        if len(claims) > 1:
            route = route_full_id_with_snapshots(bead_id, claims)
            store = None if route is None else route.store
            if store is not None:
                return frozenset({str(store.project_key)})
        return frozenset(str(snapshot.origin.project_key) for snapshot in claims)
    except Exception as exc:
        raise SaseApiError("bead_project_keys", exc) from exc


@dataclass(frozen=True)
class CanceledWork:
    """What SASE says about the agents behind a bead that a person canceled."""

    #: False only after a complete look that found nothing left to stop or finish.
    remaining: bool
    #: How many commits those agents landed.
    commits: int = 0


class BeadCancels(Protocol):
    """How the bridge cancels a bead for a person (:class:`SaseBeadCancels`).

    ``cancel`` and ``inspect`` answer ``None`` when no person's cancel is in force
    on the bead, for instance because its agent closed it first.
    """

    def ready(self) -> bool: ...

    def target_canceled(self, project: str, bead_id: str) -> bool: ...

    def cancel(
        self,
        project: str,
        bead_id: str,
        *,
        reason: str,
        seconds: float,
        withdrawal: Request | None = None,
    ) -> CanceledWork | None: ...

    def inspect(self, project: str, bead_id: str) -> CanceledWork | None: ...


def bead_cancel_available() -> bool:
    """Whether this sase stops the agents of a bead that a person cancels.

    False for an older sase, and when ``bead.cancel.stops_agents`` is off.
    """
    try:
        from sase.agent.bead_cancel import (
            bead_cancel_verdicts,
            cancel_stops_agents,
            covering_close_events,
        )
        from sase.agent.bead_stop import inspect_bead_agents, stop_bead_agents
        from sase.bead.changes.origin import bead_event_origin

        for needed in (
            covering_close_events,
            inspect_bead_agents,
            stop_bead_agents,
            bead_event_origin,
        ):
            if not callable(needed):
                return False
        bead_cancel_verdicts([], [])  # an older core lacks the rule
        return bool(cancel_stops_agents())
    except Exception:
        return False


def _cancel_message(bead_id: str) -> str:
    return f"chore(beads): cancel bob bead {bead_id}"


def cancel_in_store(
    checkout: Path,
    bead_id: str,
    *,
    reason: str,
    withdrawal: Request | None = None,
    operation_context: Any | None = None,
) -> bool | None:
    """Cancel one bead and everything open below it, for the person who asked.

    A bead that is closed already stays as it is. A cancel that an earlier attempt left
    without a commit is committed now. Returns whether the cancel reached the remote, or
    ``None`` when the bead was closed any other way.
    """
    from sase.bead.changes.origin import bead_event_origin
    from sase.bead.cli_common import auto_commit_bead_store, bead_store_mutation

    # The scheduler's jobs hand down ``host``, whose cancels stop nobody.
    with (
        bead_event_origin("bridge"),
        bead_store_mutation(
            cwd=checkout,
            no_push=True,
            mutation_origin="machine",
            operation_context=operation_context,
        ) as mutation,
    ):
        project = mutation.project
        record = BeadRecord.of(project.show(bead_id))
        if withdrawal is not None:
            draft = withdrawal_target(
                withdrawal,
                _matching_beads(project.list_issues(), withdrawal.external_ref),
            )
            if draft.id != bead_id:
                raise SaseApiError("withdrawal_conflict")
        if record.is_closed and record.resolution != CANCELED_RESOLUTION:
            return None
        if not record.is_closed:
            project.close(
                [bead_id],
                reason=reason,
                resolution=CANCELED_RESOLUTION,
                author=DRAFT_AUTHOR,
                force=withdrawal is None,
            )
            mutation.commit(_cancel_message(bead_id))
        beads_dir = Path(project.beads_dir)
    if record.is_closed:
        # The mutation commits only what it changed itself.
        auto_commit_bead_store(
            _cancel_message(bead_id),
            cwd=checkout,
            push_after_commit=False,
            mutation_origin="machine",
            operation_context=operation_context,
        )
    # Again after a crash or a failed push: the cancel may be only here.
    return _publish_cancel(beads_dir, bead_id)


def _publish_cancel(beads_dir: Path, bead_id: str) -> bool:
    """Push the cancel. Whether it is out, and not only what was committed before it.

    A failed commit raises nothing, and a push that found another one at work reports
    success when the remote has the last commit. So a store with a remote must have
    nothing left to commit. One without has nothing to wait for.
    """
    from sase.bead.sync import bead_state_is_clean, verify_bead_store_published

    published, _ = _publish(beads_dir, bead_id)
    if not published or not verify_bead_store_published(beads_dir).applicable:
        return published
    return bool(bead_state_is_clean(beads_dir))


def commit_canceled_draft_in_store(
    checkout: Path, request: Request, *, operation_context: Any | None = None
) -> None:
    """Commit the cancel of the request's draft that an earlier attempt left behind.

    A store with uncommitted changes cannot be refreshed, so nobody could look at the
    draft again. This closes nothing. It refuses unless the unused draft of this very
    request is canceled already, and that close is all there is to commit.
    """
    from sase.bead.cli_common import auto_commit_bead_store, bead_store_mutation
    from sase.bead.sync import bead_state_is_clean

    with bead_store_mutation(
        cwd=checkout,
        no_push=True,
        mutation_origin="machine",
        operation_context=operation_context,
    ) as mutation:
        project = mutation.project
        draft = withdrawal_target(
            request, _matching_beads(project.list_issues(), request.external_ref)
        )
        if draft.id != request.bead_id or draft.resolution != CANCELED_RESOLUTION:
            raise SaseApiError("withdrawal_conflict")
        beads_dir = Path(project.beads_dir)
        if bead_state_is_clean(beads_dir):
            return
        if not _only_cancel_is_uncommitted(beads_dir, draft.id):
            raise SaseApiError("withdrawal_conflict")
        auto_commit_bead_store(
            _cancel_message(draft.id),
            cwd=checkout,
            push_after_commit=False,
            already_locked=True,
            mutation_origin="machine",
            operation_context=operation_context,
        )
        if not bead_state_is_clean(beads_dir):
            raise SaseApiError("withdrawal_uncommitted")


def _only_cancel_is_uncommitted(beads_dir: Path, bead_id: str) -> bool:
    """Whether one cancel at the end of the bead's own events is all that changed."""

    def git(*args: str) -> bytes:
        return subprocess.run(
            ["git", *args],
            cwd=beads_dir,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout

    stream = f"events/streams/{bead_id}.jsonl"
    prefix = git("rev-parse", "--show-prefix").decode().strip()
    status = git("status", "--porcelain", "-z", "--untracked-files=all", "--", ".")
    changes = [entry.decode() for entry in status.split(b"\0") if entry]
    if [(entry[:2].strip(), entry[3:]) for entry in changes] != [
        ("M", f"{prefix}{stream}")
    ]:
        return False
    before = git("show", f"HEAD:./{stream}")
    after = (beads_dir / stream).read_bytes()
    if not after.startswith(before):
        return False
    try:
        (event,) = map(json.loads, after[len(before) :].splitlines())
        return bool(
            event["operation"] == "issue_closed"
            and event["issue_id"] == bead_id
            and event["payload"]["resolution"] == CANCELED_RESOLUTION
        )
    except (ValueError, KeyError, TypeError):
        return False


def canceled_work(
    project: str, bead_id: str, beads_dir: Path, *, seconds: float | None = None
) -> CanceledWork | None:
    """What is left of a canceled bead's agents, as ``beads_dir`` has the bead.

    With ``seconds`` it stops them first and waits about that long. ``None``
    when no person's cancel is in force on the bead.
    """
    from sase.agent.bead_cancel import covering_close_events
    from sase.agent.bead_stop import inspect_bead_agents, stop_bead_agents

    if bead_id not in covering_close_events(beads_dir, [bead_id]):
        return None
    if seconds is None:
        report = inspect_bead_agents(project, [bead_id], beads_dir=beads_dir)
    else:
        report = stop_bead_agents(
            project,
            [bead_id],
            deadline=time.monotonic() + seconds,
            beads_dir=beads_dir,
        )
    return CanceledWork(remaining=report.remaining, commits=len(report.commits))


class SaseBeadCancels:
    """:class:`BeadCancels` over the installed sase."""

    def __init__(self, *, open_store: StoreOpener = machine_store) -> None:
        self._open_store = open_store
        self._reads: RunReads | None = None
        self._ready: bool | None = None

    def for_run(self, reads: RunReads) -> SaseBeadCancels:
        """A copy that counts its store openings and forgets the beads it cancels."""
        scoped = copy(self)
        scoped._reads = reads
        scoped._open_store = reads.counted(self._open_store)
        return scoped

    def ready(self) -> bool:
        if self._ready is None:
            self._ready = bead_cancel_available()
        return self._ready

    def target_canceled(self, project: str, bead_id: str) -> bool:
        if self._reads is not None:
            return self._reads.target_canceled(project, bead_id)
        return self.inspect(project, bead_id) is not None

    def cancel(
        self,
        project: str,
        bead_id: str,
        *,
        reason: str,
        seconds: float,
        withdrawal: Request | None = None,
    ) -> CanceledWork | None:
        """Cancel the bead, then stop its agents; repeat it until nothing remains."""
        try:
            with self._open_store(project) as (checkout, beads_dir, context):
                published = cancel_in_store(
                    checkout,
                    bead_id,
                    reason=reason,
                    withdrawal=withdrawal,
                    operation_context=context,
                )
                if published is None:
                    return None
                # sase's own job stops the agents too, once it can see the cancel.
                _schedule_convergence(project)
                work = canceled_work(project, bead_id, beads_dir, seconds=seconds)
        except Exception as exc:
            raise SaseApiError("bead_cancel", exc) from exc
        finally:
            if self._reads is not None:
                self._reads.forget_beads(project)
        if work is None or published:
            return work
        return replace(work, remaining=True)

    def inspect(self, project: str, bead_id: str) -> CanceledWork | None:
        """Look only. The store people write to can be ahead of the machine's own."""
        from sase.bead.store_locator import canonical_beads_dir_for_project

        with suppress(Exception):
            beads_dir = canonical_beads_dir_for_project(project)
            if beads_dir is not None:
                found = canceled_work(project, bead_id, beads_dir)
                if found is not None:
                    return found
        try:
            with self._open_store(project) as (_checkout, beads_dir, _context):
                return canceled_work(project, bead_id, beads_dir)
        except Exception as exc:
            raise SaseApiError("bead_inspect_agents", exc) from exc


# --------------------------------------------------------------------------- #
# Launch gates
# --------------------------------------------------------------------------- #

#: The gate kind every launch gate uses: author-defined options and commands.
GATE_KIND: Final = "custom"


def validate_gate_spec(spec: Mapping[str, Any]) -> None:
    """Validate a launch-gate spec the way ``create_gate`` will, writing nothing."""
    from sase.notification_gates.adapter_registry import adapter_for_kind
    from sase.notification_gates.models import GateSpec
    from sase.notification_gates.validation import validate_gate_spec as validate

    parsed = GateSpec.from_mapping(dict(spec))
    validate(parsed, adapter_for_kind(parsed.kind))


def gate_state(request_id: str) -> GateState:
    """Where one launch gate is: missing, pending, answered, or cancelled."""
    from sase.notification_gates.paths import bundle_paths
    from sase.notification_gates.poller import poll_gate

    paths = bundle_paths(GATE_KIND, request_id)
    if not paths.request.is_file():
        return "missing"
    polled = poll_gate(paths.root)
    if polled is None:
        return "pending"
    return "answered" if polled.status in ("responded", "failed") else "cancelled"


class SaseGates:
    """:class:`Gates` over the installed sase's durable gate service."""

    def create(self, spec: Mapping[str, Any]) -> GateRef:
        from sase.notification_gates.service import create_gate

        try:
            result = create_gate(dict(spec))
        except Exception as exc:
            raise SaseApiError("gate_create", exc) from exc
        return GateRef(
            request_id=result.request_id, notification_id=result.notification_id
        )

    def state(self, request_id: str) -> GateState:
        try:
            return gate_state(request_id)
        except Exception as exc:
            raise SaseApiError("gate_state", exc) from exc

    def cancel(self, request_id: str, *, reason: str) -> bool:
        """Cancel a pending gate; ``False`` when it is missing or already closed."""
        from sase.notification_gates.executor import cancel_gate
        from sase.notification_gates.models import GateError
        from sase.notification_gates.paths import bundle_paths

        try:
            paths = bundle_paths(GATE_KIND, request_id)
            if not paths.request.is_file() or paths.cancellation.exists():
                return False
            cancel_gate(paths.root, reason=reason, source=GATE_SOURCE)
        except GateError as exc:
            if exc.code == "already_answered":
                return False
            raise SaseApiError("gate_cancel", exc) from exc
        except Exception as exc:
            raise SaseApiError("gate_cancel", exc) from exc
        return True

    def command_script(self, body: str) -> str:
        """An option command script that runs ``body`` in this Python."""
        from sase.notification_gates.entrypoints import python_gate_command_script

        script: str = python_gate_command_script(body)
        return script

    def presentation(self, request_id: str) -> tuple[str, ...]:
        """Title and body notes of one gate, or empty when it is missing."""
        import json

        from sase.notification_gates.paths import bundle_paths

        paths = bundle_paths(GATE_KIND, request_id)
        if not paths.request.is_file():
            return ()
        try:
            data = json.loads(paths.request.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return ()
        if not isinstance(data, Mapping):
            return ()
        pres = data.get("presentation")
        if not isinstance(pres, Mapping):
            return ()
        title = pres.get("title")
        notes = pres.get("notes")
        parts: list[str] = []
        if isinstance(title, str) and title.strip():
            parts.append(title)
        if isinstance(notes, list):
            parts.extend(str(note) for note in notes if note)
        return tuple(parts)


# --------------------------------------------------------------------------- #
# Launch
# --------------------------------------------------------------------------- #


class SaseLauncher:
    """:class:`Launcher` over ``sase.bead.task_launch``."""

    def __init__(self) -> None:
        self._reads: RunReads | None = None

    def for_run(self, reads: RunReads) -> SaseLauncher:
        """A copy that forgets a project's beads when it launches one of them."""
        scoped = copy(self)
        scoped._reads = reads
        return scoped

    def submit(self, project: str, bead_id: str) -> LaunchAck:
        from sase.bead.task_launch import submit_task_launch_for_project

        if self._reads is not None:
            self._reads.forget_beads(project)
        proc = submit_task_launch_for_project(project, bead_id, origin=LAUNCH_ORIGIN)
        return LaunchAck(proc_id=str(proc.proc_id), status=str(proc.status))


# --------------------------------------------------------------------------- #
# Named agents and notifications
# --------------------------------------------------------------------------- #

WAITING_FILE: Final = "waiting.json"
PENDING_QUESTION_FILE: Final = "pending_question.json"
PENDING_GATE_FILE: Final = ".sase_gate_pending"
NOTIFY_SENDER: Final = "bob-dispatch"


@dataclass(frozen=True)
class NamedAgentRecord:
    """One named agent harvest can map, from sase's indexed lookup."""

    name: str
    artifacts_dir: Path | None
    is_done: bool
    outcome: str | None
    is_live: bool

    @property
    def has_wait_marker(self) -> bool:
        if self.artifacts_dir is None:
            return False
        return (self.artifacts_dir / WAITING_FILE).is_file()

    @property
    def has_pending_question(self) -> bool:
        if self.artifacts_dir is None:
            return False
        return (self.artifacts_dir / PENDING_QUESTION_FILE).is_file()

    @property
    def has_pending_gate(self) -> bool:
        if self.artifacts_dir is None:
            return False
        return (
            self.has_pending_question
            or (self.artifacts_dir / PENDING_GATE_FILE).is_file()
        )

    @property
    def waiting(self) -> bool:
        """Legacy combined marker view used by unenforced dispatch callers."""
        return self.has_wait_marker or self.has_pending_gate


@dataclass(frozen=True)
class AgentLookup:
    """The result of one per-name lookup. ``unavailable`` writes nothing."""

    agent: NamedAgentRecord | None = None
    live_count: int = 0
    unavailable: bool = False
    pending_gate: bool = False

    @property
    def waiting(self) -> bool:
        if self.pending_gate:
            return True
        return bool(self.agent is not None and self.agent.waiting)


class Agents(Protocol):
    """Named-agent lookup harvest and ``sase bob refresh`` share."""

    def lookup(self, name: str) -> AgentLookup: ...


@dataclass(frozen=True)
class HostCompletionRecord:
    """One host-completion verdict, shaped like ``sase.agent.host_completion``."""

    verdict: str
    outcome: str | None = None
    finalizer_status: str | None = None
    commits: tuple[str, ...] = ()
    artifacts: tuple[str, ...] = ()
    host: str | None = None
    model: str | None = None
    launched_at: str | None = None
    ended_at: float | None = None
    latest_turn: str | None = None
    waiting: bool = False
    pending_gate_id: str | None = None
    pending_notification_id: str | None = None
    pending_gate_kind: str | None = None
    recovery: Literal["pending", "active", "none", "unknown"] | None = None


class HostCompletionLookup(Protocol):
    """``sase.agent.host_completion.lookup`` as harvest calls it."""

    def lookup(self, name: str) -> HostCompletionRecord | None: ...


def _copy_host_completion(
    found: object, expected_cls: type[Any]
) -> HostCompletionRecord:
    if not isinstance(found, expected_cls) or not getattr(found, "verdict", None):
        return HostCompletionRecord(verdict="unknown")
    ended = getattr(found, "ended_at", None)
    return HostCompletionRecord(
        verdict=str(found.verdict),
        outcome=_optional_text(getattr(found, "outcome", None)),
        finalizer_status=_optional_text(getattr(found, "finalizer_status", None)),
        commits=tuple(getattr(found, "commits", ()) or ()),
        artifacts=tuple(getattr(found, "artifacts", ()) or ()),
        host=_optional_text(getattr(found, "host", None)),
        model=_optional_text(getattr(found, "model", None)),
        launched_at=_optional_text(getattr(found, "launched_at", None)),
        ended_at=(
            ended
            if isinstance(ended, int | float) and not isinstance(ended, bool)
            else None
        ),
        latest_turn=_optional_text(getattr(found, "latest_turn", None)),
        waiting=getattr(found, "waiting", False) is True,
        pending_gate_id=_optional_text(getattr(found, "pending_gate_id", None)),
        pending_notification_id=_optional_text(
            getattr(found, "pending_notification_id", None)
        ),
        pending_gate_kind=_optional_text(getattr(found, "pending_gate_kind", None)),
        recovery=(
            getattr(found, "recovery", None)
            if getattr(found, "recovery", None)
            in {"pending", "active", "none", "unknown"}
            else None
        ),
    )


class SaseHostCompletion:
    """:class:`HostCompletionLookup` over the installed sase plugin API."""

    def __init__(self) -> None:
        self._reads: RunReads | None = None

    def for_run(self, reads: RunReads) -> SaseHostCompletion:
        """A copy that answers from the run's one index read: see :class:`RunReads`."""
        scoped = copy(self)
        scoped._reads = reads
        return scoped

    def lookup(self, name: str) -> HostCompletionRecord | None:
        if self._reads is not None:
            seen = self._reads.agent(name)
            if seen is not None:
                return seen.completion
            self._reads.counts[INDEX_READS] += 1
        try:
            from sase.agent.host_completion import HostCompletion
            from sase.agent.host_completion import lookup as _lookup
        except ImportError:
            return None
        try:
            found = _lookup(name)
        except Exception:  # unreadable records degrade to unknown, never raise
            return HostCompletionRecord(verdict="unknown")
        if found is None:
            return None
        return _copy_host_completion(found, HostCompletion)


@dataclass(frozen=True)
class ResearchReportFacts:
    """One durable explicit canonical research report owned by an agent."""

    artifact_id: str
    ref: str
    label: str
    agent_name: str
    source_path: str | None = None


@dataclass(frozen=True)
class ResearchClanRecord:
    """Host-completion and canonical-report state for one research clan."""

    clan: str
    lead_name: str
    lead: HostCompletionRecord | None = None
    linker_name: str | None = None
    linker: HostCompletionRecord | None = None
    researchers: Mapping[str, HostCompletionRecord] = field(default_factory=dict)
    canonical_report: ResearchReportFacts | None = None


class ResearchClanLookup(Protocol):
    """Typed read adapter over ``sase.agent.host_completion`` research helpers."""

    def lookup_clan(self, clan: str) -> ResearchClanRecord | None: ...

    def lookup_report(self, agent_name: str) -> tuple[ResearchReportFacts, ...]: ...


def _copy_research_report(
    found: object, expected_cls: type[Any]
) -> ResearchReportFacts | None:
    if not isinstance(found, expected_cls):
        return None
    artifact_id = _optional_text(getattr(found, "artifact_id", None))
    ref = _optional_text(getattr(found, "ref", None))
    label = _optional_text(getattr(found, "label", None))
    agent_name = _optional_text(getattr(found, "agent_name", None))
    if not (artifact_id and ref and label and agent_name):
        return None
    return ResearchReportFacts(
        artifact_id=artifact_id,
        ref=ref,
        label=label,
        agent_name=agent_name,
        source_path=_optional_text(getattr(found, "source_path", None)),
    )


def _unknown_clan(clan: str) -> ResearchClanRecord:
    return ResearchClanRecord(
        clan=clan,
        lead_name=f"{clan}.final",
        lead=HostCompletionRecord(verdict="unknown"),
    )


def _copy_research_clan(clan: str, found: Any) -> ResearchClanRecord | None:
    from sase.agent.host_completion import (
        HostCompletion,
        ResearchClanStatus,
        ResearchReportRecord,
    )

    if found is None:
        return None
    if not isinstance(found, ResearchClanStatus):
        return _unknown_clan(clan)
    lead = (
        _copy_host_completion(found.lead, HostCompletion)
        if found.lead is not None
        else None
    )
    linker = (
        _copy_host_completion(found.linker, HostCompletion)
        if found.linker is not None
        else None
    )
    raw_researchers = getattr(found, "researchers", None)
    researchers: dict[str, HostCompletionRecord] = {}
    if isinstance(raw_researchers, Mapping):
        for name, entry in sorted(raw_researchers.items()):
            if isinstance(name, str) and name:
                researchers[name] = _copy_host_completion(entry, HostCompletion)
    report = (
        _copy_research_report(found.canonical_report, ResearchReportRecord)
        if found.canonical_report is not None
        else None
    )
    return ResearchClanRecord(
        clan=_optional_text(found.clan) or clan,
        lead_name=_optional_text(found.lead_name) or f"{clan}.final",
        lead=lead,
        linker_name=_optional_text(found.linker_name),
        linker=linker,
        researchers=researchers,
        canonical_report=report,
    )


class SaseResearchClan:
    """:class:`ResearchClanLookup` over ``sase.agent.host_completion``."""

    def __init__(self) -> None:
        self._reads: RunReads | None = None

    def for_run(self, reads: RunReads) -> SaseResearchClan:
        """A copy that answers from the run's one index read: see :class:`RunReads`."""
        scoped = copy(self)
        scoped._reads = reads
        return scoped

    def lookup_clan(self, clan: str) -> ResearchClanRecord | None:
        if self._reads is not None:
            seen = self._reads.clan(clan)
            if seen is not None:
                return seen[0]
            self._reads.counts[INDEX_READS] += 1
        try:
            from sase.agent.host_completion import lookup_research_clan
        except ImportError:
            return None
        try:
            found = lookup_research_clan(clan)
        except Exception:
            return _unknown_clan(clan)
        return _copy_research_clan(clan, found)

    def lookup_report(self, agent_name: str) -> tuple[ResearchReportFacts, ...]:
        try:
            from sase.agent.host_completion import (
                ResearchReportRecord,
                lookup_research_report,
            )
        except ImportError:
            return ()
        if self._reads is not None:
            self._reads.counts[INDEX_READS] += 1
        try:
            found = lookup_research_report(agent_name)
        except Exception:
            return ()
        copied = [
            _copy_research_report(item, ResearchReportRecord) for item in (found or ())
        ]
        return tuple(item for item in copied if item is not None)


@dataclass
class FakeResearchClan:
    """In-memory :class:`ResearchClanLookup` for unit tests."""

    clans: dict[str, ResearchClanRecord | None] = field(default_factory=dict)
    reports: dict[str, tuple[ResearchReportFacts, ...]] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    unavailable: bool = False

    def lookup_clan(self, clan: str) -> ResearchClanRecord | None:
        self.calls.append(("clan", clan))
        if self.unavailable:
            return ResearchClanRecord(
                clan=clan,
                lead_name=f"{clan}.final",
                lead=HostCompletionRecord(verdict="unknown"),
            )
        return self.clans.get(clan)

    def lookup_report(self, agent_name: str) -> tuple[ResearchReportFacts, ...]:
        self.calls.append(("report", agent_name))
        if self.unavailable:
            return ()
        return self.reports.get(agent_name, ())

    def seed_clan(
        self,
        clan: str,
        *,
        lead_name: str | None = None,
        lead: HostCompletionRecord | None = None,
        linker_name: str | None = None,
        linker: HostCompletionRecord | None = None,
        researchers: Mapping[str, HostCompletionRecord] | None = None,
        canonical_report: ResearchReportFacts | None = None,
    ) -> ResearchClanRecord:
        record = ResearchClanRecord(
            clan=clan,
            lead_name=lead_name or f"{clan}.final",
            lead=lead,
            linker_name=linker_name,
            linker=linker,
            researchers=dict(researchers or {}),
            canonical_report=canonical_report,
        )
        self.clans[clan] = record
        return record

    def seed_report(
        self, agent_name: str, *reports: ResearchReportFacts
    ) -> tuple[ResearchReportFacts, ...]:
        stored = tuple(reports)
        self.reports[agent_name] = stored
        return stored

    def miss(self, clan: str) -> None:
        self.clans[clan] = None


@dataclass(frozen=True)
class TaskSwarmMemberRecord:
    """One planned member of a task swarm, as its newest run stands."""

    #: The name that sase planned, with the bead's ID in front.
    name: str
    #: Who does its work now: ``name`` itself, or its newest retry.
    agent_name: str
    completion: HostCompletionRecord


@dataclass(frozen=True)
class TaskSwarmRecord:
    """The owner and every launched member of one bead's task swarm."""

    bead_id: str
    #: ``None`` when the host's records are unreadable or do not agree.
    owner_name: str | None = None
    members: Mapping[str, TaskSwarmMemberRecord] = field(default_factory=dict)

    @property
    def unreadable(self) -> bool:
        return self.owner_name is None

    @property
    def owner(self) -> TaskSwarmMemberRecord | None:
        return None if self.owner_name is None else self.members.get(self.owner_name)


class TaskSwarmLookup(Protocol):
    """``sase.agent.host_completion.lookup_task_swarm`` as the bridge calls it."""

    def lookup(self, bead_id: str) -> TaskSwarmRecord | None: ...


def task_swarm_lookup_present() -> bool:
    """Whether the installed sase can say how each member of a task swarm stands."""
    try:
        from sase.agent.host_completion import lookup_task_swarm
    except ImportError:
        return False
    return callable(lookup_task_swarm)


def _copy_task_swarm(bead_id: str, found: Any) -> TaskSwarmRecord | None:
    from sase.agent.host_completion import HostCompletion, TaskSwarmStatus

    if found is None:
        return None
    if not isinstance(found, TaskSwarmStatus):
        return TaskSwarmRecord(bead_id)
    return TaskSwarmRecord(
        bead_id=bead_id,
        owner_name=_optional_text(found.owner_name),
        members={
            name: TaskSwarmMemberRecord(
                name=name,
                agent_name=_optional_text(member.agent_name) or name,
                completion=_copy_host_completion(member.completion, HostCompletion),
            )
            for name, member in found.members.items()
        },
    )


class SaseTaskSwarms:
    """:class:`TaskSwarmLookup` over the installed sase.

    ``None`` means that the bead has no swarm, or that this sase cannot look one up.
    """

    def __init__(self) -> None:
        self._reads: RunReads | None = None

    def for_run(self, reads: RunReads) -> SaseTaskSwarms:
        """A copy that answers from the run's one index read: see :class:`RunReads`."""
        scoped = copy(self)
        scoped._reads = reads
        return scoped

    def lookup(self, bead_id: str) -> TaskSwarmRecord | None:
        if not task_swarm_lookup_present():
            return None
        if self._reads is not None:
            seen = self._reads.swarm(bead_id)
            if seen is not None:
                return seen[0]
            self._reads.counts[INDEX_READS] += 1
        from sase.agent.host_completion import lookup_task_swarm

        try:
            found = lookup_task_swarm(bead_id)
        except Exception:  # unreadable records prove nothing about anyone
            return TaskSwarmRecord(bead_id)
        return _copy_task_swarm(bead_id, found)


@dataclass
class FakeTaskSwarms:
    """In-memory :class:`TaskSwarmLookup` for unit tests."""

    swarms: dict[str, TaskSwarmRecord | None] = field(default_factory=dict)

    def lookup(self, bead_id: str) -> TaskSwarmRecord | None:
        return self.swarms.get(bead_id)

    def seed(
        self, bead_id: str, owner: str, **members: HostCompletionRecord
    ) -> TaskSwarmRecord:
        """A swarm by its short names. ``owner`` is one of them."""
        record = TaskSwarmRecord(
            bead_id,
            owner_name=f"{bead_id}.{owner}",
            members={
                f"{bead_id}.{name}": TaskSwarmMemberRecord(
                    f"{bead_id}.{name}", f"{bead_id}.{name}", completion
                )
                for name, completion in members.items()
            },
        )
        self.swarms[bead_id] = record
        return record


def _optional_text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


class Notifier(Protocol):
    """One failure notification, already deduped by the ledger."""

    def notify(
        self, *, key: str, title: str, notes: Sequence[str], icon: str = "⚠"
    ) -> None: ...


class LookupUnavailable(SaseApiError):
    """sase could not prove a named-agent hit or miss."""

    def __init__(self, cause: BaseException | None = None) -> None:
        super().__init__("named_agent", cause)


class SaseAgents:
    """:class:`Agents` over ``find_named_agent(..., include_dead=True)``.

    :meth:`for_run` returns a copy that looks all of a run's agents up together, with
    the same results.
    """

    def __init__(self) -> None:
        self._reads: RunReads | None = None

    def for_run(self, reads: RunReads) -> SaseAgents:
        """These agents for one run: see :class:`RunReads`."""
        scoped = copy(self)
        scoped._reads = reads
        return scoped

    def lookup(self, name: str) -> AgentLookup:
        if self._reads is not None:
            seen = self._reads.agent(name)
            if seen is not None:
                return seen.lookup
            self._reads.counts[INDEX_READS] += 1
        try:
            from sase.agent.names._lookup_named import (
                AgentNamedLookupUnavailable,
                find_named_agent,
            )
        except ImportError:
            # A sase without the indexed lookup cannot prove a hit or a miss:
            # write nothing, so the note's stale observed_at reads Checking.
            return AgentLookup(unavailable=True)

        try:
            found = find_named_agent(name, include_dead=True)
        except AgentNamedLookupUnavailable:
            return AgentLookup(unavailable=True)
        return _agent_lookup(found, alive=_process_alive)


def _agent_lookup(found: Any, *, alive: Callable[[Path | None], bool]) -> AgentLookup:
    """sase's named agent as the bridge reads it; ``None`` is a proven miss."""
    if found is None:
        return AgentLookup()
    artifacts = Path(found.artifacts_dir) if found.artifacts_dir else None
    live = not found.is_done and alive(artifacts)
    record = NamedAgentRecord(
        name=found.name,
        artifacts_dir=artifacts,
        is_done=bool(found.is_done),
        outcome=found.outcome,
        is_live=live,
    )
    return AgentLookup(
        agent=record,
        live_count=1 if live else 0,
        pending_gate=record.has_pending_gate,
    )


def _process_alive(artifacts: Path | None) -> bool:
    if artifacts is None:
        return False
    from sase.agent.names._common import is_process_alive

    from bob_sase.launch import read_agent_meta

    meta = dict(read_agent_meta(artifacts))
    return bool(is_process_alive(meta, artifacts))


class SaseNotifier:
    """:class:`Notifier` over ``sase.notifications.store.upsert_notification``."""

    def notify(
        self, *, key: str, title: str, notes: Sequence[str], icon: str = "⚠"
    ) -> None:
        from sase.notifications.models import Notification
        from sase.notifications.store import upsert_notification

        notification = Notification(
            id=str(uuid4()),
            timestamp=datetime.now(UTC).isoformat(),
            sender=NOTIFY_SENDER,
            icon=icon,
            notes=[title, *notes],
            tags=["bob-dispatch"],
            dedup_key=key,
        )
        # The Rust store refuses a dedup_key without a plus-one note, even on
        # the create branch. The title is bridge-owned (bead ID + static
        # reason), never vault text, so it is a safe nonempty note.
        plus_one_note = title.strip() or key.strip() or NOTIFY_SENDER
        try:
            upsert_notification(notification, plus_one_note=plus_one_note)
        except Exception as exc:
            raise SaseApiError("notify", exc) from exc


#: The bridge source key the tick reports under every tick.
ADMISSION_VIA: Final = "bob-tag"
#: The ``by`` stamp the bridge records on every grant it owns.
BRIDGE_BY: Final = "bridge:bob_sase"
#: Intake modes the journal accepts.
ADMISSION_INTAKES: Final = frozenset({"on", "off", "tripped"})


def _normalize_proc_status(
    value: object,
) -> Literal["active", "finished", "missing", "unavailable"]:
    """Coerce host proc-status values to the four safe literal states."""
    if value == "active":
        return "active"
    if value == "finished":
        return "finished"
    if value == "missing":
        return "missing"
    return "unavailable"


#: ``recipe``: the same block fails every time. ``environment``: this host could not
#: launch it now. ``blocked``: the task waits for another bead.
LaunchRefusalKind = Literal["recipe", "environment", "blocked"]
LAUNCH_REFUSAL_KINDS: Final[tuple[LaunchRefusalKind, ...]] = (
    "recipe",
    "environment",
    "blocked",
)


@dataclass(frozen=True)
class LaunchRefusal:
    """Why one launch proc started no agent, in words that are safe to show."""

    kind: LaunchRefusalKind
    reason: str

    @classmethod
    def of(cls, payload: object) -> LaunchRefusal | None:
        """``None`` for anything but a known kind with a reason."""
        if not isinstance(payload, Mapping):
            return None
        kind, reason = payload.get("kind"), payload.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return None
        for known in LAUNCH_REFUSAL_KINDS:
            if kind == known:
                return cls(known, " ".join(reason.split()))
        return None


class Admission(Protocol):
    """The approved-launch calls the tick makes (:class:`SaseAdmission`)."""

    def is_enabled(self) -> bool: ...

    def report(self, *, intake: str, unreviewed: int) -> dict[str, Any]: ...

    def launch_proc_status(
        self, project: str, bead_id: str, proc_id: str
    ) -> Literal["active", "finished", "missing", "unavailable"]: ...

    def launch_refusal(
        self, project: str, bead_id: str, proc_id: str
    ) -> LaunchRefusal | None: ...

    def grant(
        self,
        *,
        project: str,
        bead_id: str,
        request_id: str,
        generation: int,
        via: str = ADMISSION_VIA,
        by: str = BRIDGE_BY,
    ) -> dict[str, Any]: ...

    def status(self) -> dict[str, Any]: ...

    def reservation(self, project: str, request_id: str) -> dict[str, Any] | None: ...

    def revoke(self, project: str, request_id: str) -> dict[str, Any]: ...

    def evaluate(
        self,
        *,
        project_beads: list[dict[str, Any]],
        launch_proofs: list[dict[str, Any]] | None = None,
        tick_admitted: int = 0,
        snapshot: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]: ...


class SaseAdmission:
    """:class:`Admission` over ``sase.bead.approved_launch``.

    Every sase import happens inside the call, so importing this module
    stays cheap. Only the ledger selects the launch path: this adapter
    reports the flag state but never mutates authority.
    """

    def __init__(
        self,
        *,
        journal_path: Path | str | None = None,
        _report_source: Callable[..., Any] | None = None,
        _grant: Callable[..., Any] | None = None,
        _status: Callable[..., Any] | None = None,
        _reservation: Callable[..., Any] | None = None,
        _revoke: Callable[..., Any] | None = None,
        _evaluate: Callable[..., Any] | None = None,
        _is_enabled: Callable[[], bool] | None = None,
        _launch_proc_status: Callable[..., Any] | None = None,
        _launch_refusal: Callable[..., Any] | None = None,
    ) -> None:
        self._journal_path = journal_path
        self._report_source = _report_source
        self._grant = _grant
        self._status = _status
        self._reservation = _reservation
        self._revoke = _revoke
        self._evaluate = _evaluate
        self._is_enabled = _is_enabled
        self._launch_proc_status = _launch_proc_status
        self._launch_refusal = _launch_refusal

    def is_enabled(self) -> bool:
        return self.flag_status() is True

    def flag_status(self) -> bool | None:
        """Read the flag, preserving an unavailable state for handoff checks."""
        if self._is_enabled is not None:
            try:
                return bool(self._is_enabled())
            except Exception:
                return None
        try:
            from sase.feature_flags import FeatureFlag, current_flags

            return bool(current_flags().enabled(FeatureFlag.approved_launch))
        except Exception:
            return None

    def report(self, *, intake: str, unreviewed: int) -> dict[str, Any]:
        if intake not in ADMISSION_INTAKES:
            raise ValueError(f"intake must be one of on/off/tripped: {intake!r}")
        if unreviewed < 0:
            raise ValueError("unreviewed cannot be negative")
        try:
            if self._report_source is not None:
                payload = self._report_source(
                    ADMISSION_VIA,
                    intake=intake,
                    unreviewed=int(unreviewed),
                    journal_path=self._journal_path,
                )
            else:
                from sase.bead.approved_launch import report_source

                kwargs: dict[str, Any] = {
                    "intake": intake,
                    "unreviewed": int(unreviewed),
                }
                if self._journal_path is not None:
                    kwargs["journal_path"] = self._journal_path
                payload = report_source(ADMISSION_VIA, **kwargs)
        except SaseApiError:
            raise
        except Exception as exc:
            raise SaseApiError("admission_report", exc) from exc
        return dict(payload)

    def grant(
        self,
        *,
        project: str,
        bead_id: str,
        request_id: str,
        generation: int,
        via: str = ADMISSION_VIA,
        by: str = BRIDGE_BY,
    ) -> dict[str, Any]:
        if not project or not bead_id or not request_id:
            raise ValueError("grant needs project, bead_id, and request_id")
        if generation < 1:
            raise ValueError("grant needs generation >= 1")
        try:
            if self._grant is not None:
                payload = self._grant(
                    project,
                    bead_id,
                    request_id=request_id,
                    generation=int(generation),
                    via=via,
                    by=by,
                    journal_path=self._journal_path,
                )
            else:
                from sase.bead.approved_launch import grant as _grant_call

                kwargs: dict[str, Any] = {
                    "request_id": request_id,
                    "generation": int(generation),
                    "via": via,
                    "by": by,
                }
                if self._journal_path is not None:
                    kwargs["journal_path"] = self._journal_path
                payload = _grant_call(project, bead_id, **kwargs)
        except SaseApiError:
            raise
        except Exception as exc:
            raise SaseApiError("admission_grant", exc) from exc
        return dict(payload)

    def status(self) -> dict[str, Any]:
        try:
            if self._status is not None:
                payload = self._status(journal_path=self._journal_path)
            else:
                from sase.bead.approved_launch import status as _status_call

                if self._journal_path is not None:
                    payload = _status_call(journal_path=self._journal_path)
                else:
                    payload = _status_call()
        except SaseApiError:
            raise
        except Exception as exc:
            raise SaseApiError("admission_status", exc) from exc
        return dict(payload)

    def reservation(self, project: str, request_id: str) -> dict[str, Any] | None:
        try:
            if self._reservation is not None:
                found = self._reservation(
                    project, request_id, journal_path=self._journal_path
                )
            else:
                from sase.bead.approved_launch import reservation as _res_call

                if self._journal_path is not None:
                    found = _res_call(
                        project, request_id, journal_path=self._journal_path
                    )
                else:
                    found = _res_call(project, request_id)
        except SaseApiError:
            raise
        except Exception as exc:
            raise SaseApiError("admission_reservation", exc) from exc
        return None if found is None else dict(found)

    def launch_proc_status(
        self, project: str, bead_id: str, proc_id: str
    ) -> Literal["active", "finished", "missing", "unavailable"]:
        """Return the reconciled status of a reservation's exact launch proc.

        Missing APIs on an older host, invalid input, and unreadable proc
        evidence all report ``unavailable`` so harvest keeps the safe
        uncertainty path instead of deferring.
        """
        try:
            if self._launch_proc_status is not None:
                result: object = self._launch_proc_status(project, bead_id, proc_id)
            else:
                from sase.bead.approved_launch import (
                    launch_proc_status as _status_call,
                )

                result = _status_call(project, bead_id, proc_id)
        except ImportError:
            return "unavailable"
        except SaseApiError:
            return "unavailable"
        except Exception:
            return "unavailable"
        return _normalize_proc_status(result)

    def launch_refusal(
        self, project: str, bead_id: str, proc_id: str
    ) -> LaunchRefusal | None:
        """Why the exact launch proc started no agent.

        An older host without the API, and anything it cannot read, mean unknown.
        """
        try:
            if self._launch_refusal is not None:
                found: object = self._launch_refusal(project, bead_id, proc_id)
            else:
                from sase.bead.approved_launch import launch_refusal as _refusal_call

                found = _refusal_call(project, bead_id, proc_id)
        except Exception:
            return None
        return LaunchRefusal.of(found)

    def revoke(self, project: str, request_id: str) -> dict[str, Any]:
        try:
            if self._revoke is not None:
                payload = self._revoke(
                    project, request_id, journal_path=self._journal_path
                )
            else:
                from sase.bead.approved_launch import revoke as _revoke_call

                if self._journal_path is not None:
                    payload = _revoke_call(
                        project, request_id, journal_path=self._journal_path
                    )
                else:
                    payload = _revoke_call(project, request_id)
        except SaseApiError:
            raise
        except Exception as exc:
            raise SaseApiError("admission_revoke", exc) from exc
        return dict(payload)

    def evaluate(
        self,
        *,
        project_beads: list[dict[str, Any]],
        launch_proofs: list[dict[str, Any]] | None = None,
        tick_admitted: int = 0,
        snapshot: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        try:
            if self._evaluate is not None:
                decisions = self._evaluate(
                    project_beads=project_beads,
                    launch_proofs=launch_proofs,
                    tick_admitted=tick_admitted,
                    snapshot=snapshot,
                    journal_path=self._journal_path,
                )
            else:
                from sase.bead.approved_launch import build_evaluation_input
                from sase.bead.approved_launch import evaluate as _eval_call

                if snapshot is not None:
                    call_input = build_evaluation_input(
                        project_beads=list(project_beads),
                        launch_proofs=list(launch_proofs or []),
                        tick_admitted=int(tick_admitted),
                        snapshot=snapshot,
                    )
                elif self._journal_path is not None:
                    call_input = build_evaluation_input(
                        project_beads=list(project_beads),
                        launch_proofs=list(launch_proofs or []),
                        tick_admitted=int(tick_admitted),
                        journal_path=self._journal_path,
                    )
                else:
                    call_input = build_evaluation_input(
                        project_beads=list(project_beads),
                        launch_proofs=list(launch_proofs or []),
                        tick_admitted=int(tick_admitted),
                    )
                decisions = _eval_call(call_input)
        except SaseApiError:
            raise
        except Exception as exc:
            raise SaseApiError("admission_evaluate", exc) from exc
        return [dict(row) for row in decisions]


@dataclass
class FakeAdmission:
    """:class:`Admission` in memory, with the real return shapes.

    Grants are keyed by ``(project, request_id)``: an exact retry returns
    the stored row, a different bead or generation refuses as a collision.
    ``evaluate`` admits a ``preparing`` reservation again until a test clears
    ``resume_window_open``, which stands in for core's time limit.
    ``refuse_writers`` makes every writer raise the sanitized refusal the
    real SASE writers raise inside an agent run. ``fail_next`` fails the
    next call of one operation with ``SaseApiError``.
    """

    reports: dict[str, dict[str, Any]] = field(default_factory=dict)
    grants: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    reservations: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    paused: bool = False
    enabled: bool = False
    calls: list[tuple[str, ...]] = field(default_factory=list)
    refuse_writers: bool = False
    fail_next: dict[str, bool] = field(default_factory=dict)
    decisions: list[dict[str, Any]] | None = None
    last_evaluate: dict[str, Any] | None = None
    proc_statuses: dict[str, str] = field(default_factory=dict)
    refusals: dict[tuple[str, str, str], LaunchRefusal] = field(default_factory=dict)
    resume_window_open: bool = True
    _now: int = 0

    def _tick_now(self) -> int:
        self._now += 1
        return self._now

    def _refuse(self, operation: str) -> SaseApiError:
        return SaseApiError(
            operation, RuntimeError("ApprovedLaunchRefusal: writer refuses")
        )

    def _maybe_fail(self, operation: str, short: str) -> None:
        if self.refuse_writers:
            raise self._refuse(operation)
        if self.fail_next.pop(short, False):
            raise SaseApiError(operation, RuntimeError("injected"))

    def is_enabled(self) -> bool:
        self.calls.append(("is_enabled",))
        return bool(self.enabled)

    def report(self, *, intake: str, unreviewed: int) -> dict[str, Any]:
        self.calls.append(("report", intake, str(int(unreviewed))))
        if intake not in ADMISSION_INTAKES:
            raise ValueError(f"intake must be one of on/off/tripped: {intake!r}")
        if unreviewed < 0:
            raise ValueError("unreviewed cannot be negative")
        self._maybe_fail("admission_report", "report")
        row = {
            "via": ADMISSION_VIA,
            "intake": intake,
            "unreviewed": int(unreviewed),
            "observed_at": self._tick_now(),
        }
        self.reports[ADMISSION_VIA] = dict(row)
        return dict(row)

    def grant(
        self,
        *,
        project: str,
        bead_id: str,
        request_id: str,
        generation: int,
        via: str = ADMISSION_VIA,
        by: str = BRIDGE_BY,
    ) -> dict[str, Any]:
        self.calls.append(("grant", project, request_id, str(int(generation))))
        if not project or not bead_id or not request_id:
            raise ValueError("grant needs project, bead_id, and request_id")
        if generation < 1:
            raise ValueError("grant needs generation >= 1")
        self._maybe_fail("admission_grant", "grant")
        key = (project, request_id)
        prior = self.grants.get(key)
        if prior is not None:
            if prior["bead_id"] != bead_id or int(prior["generation"]) != int(
                generation
            ):
                raise SaseApiError(
                    "admission_grant", RuntimeError("collision: grant collision")
                )
            return dict(prior)
        row = {
            "project": project,
            "bead_id": bead_id,
            "request_id": request_id,
            "generation": int(generation),
            "via": via,
            "by": by,
            "granted_at": self._tick_now(),
            "state": "granted",
        }
        self.grants[key] = dict(row)
        return dict(row)

    def status(self) -> dict[str, Any]:
        self.calls.append(("status",))
        if self.fail_next.pop("status", False):
            raise SaseApiError("admission_status", RuntimeError("injected"))
        return {
            "schema_version": 1,
            "paused": bool(self.paused),
            "grants": [dict(row) for row in self.grants.values()],
            "source_reports": [dict(row) for row in self.reports.values()],
            "reservations": [dict(row) for row in self.reservations.values()],
            "daily_counts": [],
        }

    def reservation(self, project: str, request_id: str) -> dict[str, Any] | None:
        self.calls.append(("reservation", project, request_id))
        if self.fail_next.pop("reservation", False):
            raise SaseApiError("admission_reservation", RuntimeError("injected"))
        found = self.reservations.get((project, request_id))
        return None if found is None else dict(found)

    def launch_proc_status(
        self, project: str, bead_id: str, proc_id: str
    ) -> Literal["active", "finished", "missing", "unavailable"]:
        self.calls.append(("launch_proc_status", project, bead_id, proc_id))
        if self.fail_next.pop("launch_proc_status", False):
            raise SaseApiError("admission_launch_proc_status", RuntimeError("injected"))
        return _normalize_proc_status(self.proc_statuses.get(proc_id, "missing"))

    def seed_proc_status(self, proc_id: str, status: str) -> None:
        """Preset a reconciled proc status for ``launch_proc_status``."""
        self.proc_statuses[proc_id] = _normalize_proc_status(status)

    def launch_refusal(
        self, project: str, bead_id: str, proc_id: str
    ) -> LaunchRefusal | None:
        self.calls.append(("launch_refusal", project, bead_id, proc_id))
        return self.refusals.get((project, bead_id, proc_id))

    def seed_refusal(
        self,
        *,
        project: str,
        bead_id: str,
        proc_id: str,
        kind: LaunchRefusalKind,
        reason: str,
    ) -> None:
        """Record that the exact proc failed before any agent started."""
        self.proc_statuses[proc_id] = "finished"
        self.refusals[(project, bead_id, proc_id)] = LaunchRefusal(kind, reason)

    def settle_refusal(self, project: str, request_id: str) -> None:
        """What the host's admission pass does with a verified refusal."""
        key = (project, request_id)
        self.reservations[key] = {**self.reservations[key], "state": "released"}
        self.grants[key] = {**self.grants[key], "state": "retired"}

    def revoke(self, project: str, request_id: str) -> dict[str, Any]:
        self.calls.append(("revoke", project, request_id))
        self._maybe_fail("admission_revoke", "revoke")
        key = (project, request_id)
        prior = self.grants.get(key)
        if prior is None:
            raise SaseApiError(
                "admission_revoke", LookupError("grant not found: req-missing")
            )
        reserved = self.reservations.get(key)
        if reserved is not None and reserved.get("state") != "released":
            raise SaseApiError(
                "admission_revoke",
                RuntimeError("transition: resolve the reservation before revoking"),
            )
        if prior.get("state") == "retired":
            raise SaseApiError(
                "admission_revoke",
                RuntimeError("transition: a retired grant cannot be revoked"),
            )
        row = dict(prior)
        row["state"] = "revoked"
        self.grants[key] = dict(row)
        return dict(row)

    def evaluate(
        self,
        *,
        project_beads: list[dict[str, Any]],
        launch_proofs: list[dict[str, Any]] | None = None,
        tick_admitted: int = 0,
        snapshot: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        self.last_evaluate = {
            "project_beads": list(project_beads),
            "launch_proofs": list(launch_proofs or []),
            "tick_admitted": int(tick_admitted),
            "snapshot": None if snapshot is None else dict(snapshot),
        }
        self.calls.append(("evaluate",))
        if self.fail_next.pop("evaluate", False):
            raise SaseApiError("admission_evaluate", RuntimeError("injected"))
        if self.decisions is not None:
            return [dict(row) for row in self.decisions]
        return [
            {
                "project": row["project"],
                "bead_id": row["bead_id"],
                "request_id": row["request_id"],
                **self._decide(key),
            }
            for key, row in self.grants.items()
            if row.get("state") in ("granted", "admitted")
        ]

    def _decide(self, key: tuple[str, str]) -> dict[str, str]:
        """Core's verdict for one active grant with no pause, blocker, or cap."""
        reservation = self.reservations.get(key, {})
        state = reservation.get("state")
        if state is None:
            decided = ("admit", "approved", "approved")
        elif state == "launched":
            decided = ("retire", "launch_proven", "launch already proven")
        elif state == "released":
            decided = ("retire", "reservation_released", "reservation released")
        elif (
            state == "reserved"
            and reservation.get("submit_phase") == "preparing"
            and self.resume_window_open
        ):
            decided = ("admit", "submit_resumable", "resuming interrupted launch")
        else:
            decided = ("hold", "launch_unproven", "launch unproven")
        verdict, reason_code, reason_text = decided
        return {
            "verdict": verdict,
            "reason_code": reason_code,
            "reason_text": reason_text,
        }

    def seed_grant(
        self,
        *,
        project: str,
        bead_id: str,
        request_id: str,
        generation: int = 1,
        state: str = "granted",
        via: str = ADMISSION_VIA,
        by: str = BRIDGE_BY,
    ) -> dict[str, Any]:
        row = {
            "project": project,
            "bead_id": bead_id,
            "request_id": request_id,
            "generation": int(generation),
            "via": via,
            "by": by,
            "granted_at": self._tick_now(),
            "state": state,
        }
        self.grants[(project, request_id)] = dict(row)
        return dict(row)

    def seed_reservation(
        self,
        *,
        project: str,
        request_id: str,
        bead_id: str,
        state: str = "reserved",
        proc_id: str | None = None,
        acked_at: Any | None = None,
        reserved_at: Any | None = None,
        submit_phase: str | None = None,
    ) -> dict[str, Any]:
        """Preset a reservation. No *submit_phase* means an older host's row."""
        row = {
            "project": project,
            "request_id": request_id,
            "bead_id": bead_id,
            "state": state,
            "proc_id": proc_id,
            "acked_at": acked_at,
            "reserved_at": self._tick_now() if reserved_at is None else reserved_at,
            "admitted_day": "2026-12-15",
        }
        if submit_phase is not None:
            row["submit_phase"] = submit_phase
        self.reservations[(project, request_id)] = dict(row)
        grant = self.grants.get((project, request_id))
        if (
            grant is not None
            and state not in ("released",)
            and grant.get("state")
            in (
                "granted",
                "admitted",
            )
        ):
            grant = dict(grant)
            grant["state"] = "admitted"
            self.grants[(project, request_id)] = grant
        return dict(row)


@dataclass(frozen=True)
class TaskImageErrors:
    """The SASE task-image exception types, loaded lazily for ``store.py``."""

    validation: type[BaseException]
    policy: type[BaseException]
    store: type[BaseException]
    upload: type[BaseException]
    import_error: type[BaseException]


def task_image_errors() -> TaskImageErrors:
    """Exception types for HostUploader classification; never imported by store."""
    from sase.bead.attachments.task_import import (
        TaskImageImportError,
        TaskImagePolicyError,
        TaskImageStoreError,
        TaskImageUploadError,
        TaskImageValidationError,
    )

    return TaskImageErrors(
        validation=TaskImageValidationError,
        policy=TaskImagePolicyError,
        store=TaskImageStoreError,
        upload=TaskImageUploadError,
        import_error=TaskImageImportError,
    )


def task_image_source_provenance(**kwargs: Any) -> Any:
    """Construct ``TaskImageSourceProvenance`` without importing sase at module load."""
    from sase.bead.attachments.task_import import TaskImageSourceProvenance

    return TaskImageSourceProvenance(**kwargs)


def task_attachment_source_provenance(**kwargs: Any) -> Any:
    """Construct SASE's generalized task attachment provenance lazily."""
    from sase.bead.attachments.task_import import TaskAttachmentSourceProvenance

    return TaskAttachmentSourceProvenance(**kwargs)


def machine_name() -> str:
    """The SASE machine name, or ``""`` when unset."""
    from sase.config import get_machine_name

    return get_machine_name() or ""


def prepare_task_image_import(
    destination_context: Any, provenance: Any, stream: Any
) -> Any:
    """Prepare one verified task image; SASE errors propagate for HostUploader."""
    from sase.bead.attachments.task_import import (
        prepare_task_image_import as impl,
    )

    return impl(destination_context, provenance, stream)


def prepare_agent_task_image_import(
    destination_context: Any, provenance: Any, stream: Any
) -> Any:
    """Prepare one verified task image for an agent; always private."""
    from sase.bead.attachments.task_import import (
        prepare_agent_task_image_import as impl,
    )

    return impl(destination_context, provenance, stream)


def prepare_task_attachment_import(
    destination_context: Any,
    provenance: Any,
    stream: Any,
    *,
    expected_kind: str,
) -> Any:
    """Prepare one verified task mirror attachment for the requested media kind."""
    from sase.bead.attachments.task_import import (
        prepare_task_attachment_import as impl,
    )

    return impl(destination_context, provenance, stream, expected_kind=expected_kind)


def prepare_agent_task_attachment_import(
    destination_context: Any,
    provenance: Any,
    stream: Any,
    *,
    expected_kind: str,
) -> Any:
    """Prepare one verified attachment from an agent claim."""
    from sase.bead.attachments.task_import import (
        prepare_agent_task_attachment_import as impl,
    )

    return impl(destination_context, provenance, stream, expected_kind=expected_kind)


def agent_task_attachment_import_available() -> bool:
    """True when the installed SASE exposes generalized agent imports."""
    try:
        from sase.bead.attachments import task_import
    except ImportError:
        return False
    return callable(getattr(task_import, "prepare_agent_task_attachment_import", None))


def task_attachment_import_available() -> bool:
    """True when the installed SASE exposes generalized host imports."""
    try:
        from sase.bead.attachments import task_import
    except ImportError:
        return False
    return callable(getattr(task_import, "prepare_task_attachment_import", None))


def agent_task_image_import_available() -> bool:
    """True when the installed sase exposes the agent-private import entrypoint."""
    try:
        from sase.bead.attachments import task_import
    except ImportError:
        return False
    return callable(getattr(task_import, "prepare_agent_task_image_import", None))


def upload_prepared_task_image(prepared: Any) -> Any:
    """Upload one prepared task image; SASE errors propagate for HostUploader."""
    from sase.bead.attachments.task_import import (
        upload_prepared_task_image as impl,
    )

    return impl(prepared)


def upload_prepared_task_attachment(prepared: Any) -> Any:
    """Upload one prepared generalized task attachment."""
    from sase.bead.attachments.task_import import (
        upload_prepared_task_attachment as impl,
    )

    return impl(prepared)


def confirm_prepared_task_image(prepared: Any) -> None:
    """Confirm one prepared task image landed in its destination store."""
    from sase.bead.attachments.task_import import (
        confirm_prepared_task_image as impl,
    )

    impl(prepared)


def confirm_prepared_task_attachment(prepared: Any) -> None:
    """Confirm one generalized task attachment landed in its destination."""
    from sase.bead.attachments.task_import import (
        confirm_prepared_task_attachment as impl,
    )

    impl(prepared)


# --------------------------------------------------------------------------- #
# ``sase`` block analysis
# --------------------------------------------------------------------------- #


class SaseBlockAnalyzerUnavailableError(SaseApiError):
    """The installed sase has no ``sase.macro.sase_block`` analyzer.

    Callers hold the request (a host readiness hold) and never fall back to
    treating a task's ``sase`` block as absent or re-parsing it themselves.
    """


@dataclass(frozen=True)
class SaseBlockAnalysisDiagnostic:
    """One analyzer diagnostic. ``message`` may quote block text: never log it."""

    code: str
    severity: str
    #: Zero-based line within the block interior where the diagnostic starts.
    line: int
    message: str = field(default="", repr=False)

    @property
    def is_error(self) -> bool:
        return self.severity == "error"


@dataclass(frozen=True)
class SaseBlockProjectRefFacts:
    """One ``+project`` / workspace reference in a block.

    ``target`` is the display-safe token the author typed. ``identity`` is the
    resolved SASE project key: it stays out of ``repr`` and out of anything the
    bridge prints.
    """

    form: str
    name: str
    target: str
    workflow: str | None = None
    leading: bool = True
    nested: bool = False
    identity: str | None = field(default=None, repr=False)
    resolved: bool = True
    disabled: bool = False
    ambiguous: bool = False


@dataclass(frozen=True)
class SaseBlockTaskDispatchFacts:
    """The ``task_dispatch`` contract of a dispatch macro (``#research_swarm``)."""

    delivery_kind: str = "research"
    output_stores: tuple[str, ...] = ()


@dataclass(frozen=True)
class SaseBlockArgFacts:
    """One argument of a call. ``value`` is block text: never log it."""

    name: str | None
    value: str = field(repr=False)
    #: It holds a template placeholder, so its value is not known yet.
    unresolved: bool = False


@dataclass(frozen=True)
class SaseBlockMacroFacts:
    """One macro call in a block, with the dispatch facts the bridge acts on."""

    name: str
    nested: bool = False
    is_open: bool = False
    is_worker: bool = False
    is_planning_marker: bool = False
    is_dispatch: bool = False
    plan_requested: bool | None = None
    linker_requested: bool | None = None
    sets_model: bool = False
    prompt_omitted: bool = False
    resolved_name: str | None = None
    tags: tuple[str, ...] = ()
    task_dispatch: SaseBlockTaskDispatchFacts | None = None
    args: tuple[SaseBlockArgFacts, ...] = ()
    #: The text a call takes from the rest of its paragraph, as in ``#name: text``.
    framing: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class SaseBlockDirectiveFacts:
    """One ``%`` directive in a block."""

    raw_name: str
    canonical_name: str
    nested: bool = False
    is_open: bool = False
    is_identity: bool = False
    sets_model: bool = False
    args: tuple[SaseBlockArgFacts, ...] = ()


@dataclass(frozen=True)
class SaseBlockAnalysisFacts:
    """``sase.macro.sase_block.SaseBlockAnalysis`` without any sase type.

    Every derived value (``plan_requested``, ``linker_requested``,
    ``output_stores``, ``explicit_project_identity``) is read from sase's own
    analysis, so no Python re-derives block semantics. The defaults describe
    a plain direct block, so fakes only set what a test cares about.
    """

    project_refs: tuple[SaseBlockProjectRefFacts, ...] = ()
    macros: tuple[SaseBlockMacroFacts, ...] = ()
    directives: tuple[SaseBlockDirectiveFacts, ...] = ()
    has_command_substitution: bool = False
    diagnostics: tuple[SaseBlockAnalysisDiagnostic, ...] = ()
    sets_model: bool = False
    plan_requested: bool | None = False
    linker_requested: bool | None = False
    output_stores: tuple[str, ...] = ("beads", "agents", "primary")
    explicit_project_identity: str | None = field(default=None, repr=False)
    step_count: int = 0
    fork_count: int = 0

    @property
    def is_multi_agent(self) -> bool:
        return self.step_count > 1 or self.fork_count > 0

    @property
    def errors(self) -> tuple[SaseBlockAnalysisDiagnostic, ...]:
        return tuple(item for item in self.diagnostics if item.is_error)

    @property
    def has_errors(self) -> bool:
        return any(item.is_error for item in self.diagnostics)

    @property
    def top_level_project_refs(self) -> tuple[SaseBlockProjectRefFacts, ...]:
        return tuple(ref for ref in self.project_refs if not ref.nested)

    @property
    def worker_macros(self) -> tuple[SaseBlockMacroFacts, ...]:
        return tuple(macro for macro in self.macros if macro.is_worker)

    @property
    def dispatch_macros(self) -> tuple[SaseBlockMacroFacts, ...]:
        return tuple(macro for macro in self.macros if macro.is_dispatch)

    @property
    def planning_markers(self) -> tuple[SaseBlockMacroFacts, ...]:
        return tuple(macro for macro in self.macros if macro.is_planning_marker)

    @property
    def identity_directives(self) -> tuple[SaseBlockDirectiveFacts, ...]:
        return tuple(item for item in self.directives if item.is_identity)

    @property
    def has_unresolved_controls(self) -> bool:
        return self.plan_requested is None or self.linker_requested is None


class SaseBlockAnalyzer(Protocol):
    """Static analysis of one ``sase`` block interior (never executes it)."""

    def analyze(
        self,
        text: str,
        *,
        project: str | None = None,
        include_macros: bool = True,
        project_targets: Sequence[Mapping[str, Any]] | None = None,
        macros: Any | None = None,
        allow_swarms: bool = False,
    ) -> SaseBlockAnalysisFacts: ...


def _copy_diagnostic(item: Any) -> SaseBlockAnalysisDiagnostic:
    return SaseBlockAnalysisDiagnostic(
        code=str(item.code),
        severity=str(item.severity),
        line=int(item.range.start.line),
        message=str(item.message),
    )


def _copy_project_ref(ref: Any) -> SaseBlockProjectRefFacts:
    return SaseBlockProjectRefFacts(
        form=str(ref.form),
        name=str(ref.name),
        target=str(ref.target),
        workflow=_optional_text(ref.workflow),
        leading=bool(ref.leading),
        nested=bool(ref.nested),
        identity=_optional_text(ref.identity),
        resolved=bool(ref.resolved),
        disabled=bool(ref.disabled),
        ambiguous=bool(ref.ambiguous),
    )


def _copy_args(args: Iterable[Any]) -> tuple[SaseBlockArgFacts, ...]:
    return tuple(
        SaseBlockArgFacts(
            name=_optional_text(arg.name),
            value=str(arg.value),
            unresolved=bool(arg.unresolved),
        )
        for arg in args
    )


def _copy_macro(macro: Any) -> SaseBlockMacroFacts:
    dispatch = macro.task_dispatch
    return SaseBlockMacroFacts(
        name=str(macro.name),
        nested=bool(macro.nested),
        is_open=bool(macro.is_open),
        is_worker=bool(macro.is_worker),
        is_planning_marker=bool(macro.is_planning_marker),
        is_dispatch=bool(macro.is_dispatch),
        plan_requested=macro.plan_requested,
        linker_requested=macro.linker_requested,
        sets_model=bool(macro.sets_model),
        prompt_omitted=bool(macro.prompt_omitted),
        resolved_name=_optional_text(macro.resolved_name),
        tags=tuple(str(tag) for tag in macro.tags),
        task_dispatch=(
            SaseBlockTaskDispatchFacts(
                delivery_kind=str(dispatch.delivery_kind),
                output_stores=tuple(str(store) for store in dispatch.output_stores),
            )
            if dispatch is not None
            else None
        ),
        args=_copy_args(macro.args),
        framing=None if macro.framing is None else str(macro.framing.text),
    )


def _copy_directive(item: Any) -> SaseBlockDirectiveFacts:
    return SaseBlockDirectiveFacts(
        raw_name=str(item.raw_name),
        canonical_name=str(item.canonical_name),
        nested=bool(item.nested),
        is_open=bool(item.is_open),
        is_identity=bool(item.is_identity),
        sets_model=bool(item.sets_model),
        args=_copy_args(item.args),
    )


def _copy_analysis(analysis: Any) -> SaseBlockAnalysisFacts:
    """Copy sase's ``SaseBlockAnalysis`` into sase-free facts."""
    return SaseBlockAnalysisFacts(
        project_refs=tuple(_copy_project_ref(ref) for ref in analysis.project_refs),
        macros=tuple(_copy_macro(macro) for macro in analysis.macros),
        directives=tuple(_copy_directive(item) for item in analysis.directives),
        has_command_substitution=bool(analysis.has_command_substitution),
        diagnostics=tuple(_copy_diagnostic(item) for item in analysis.diagnostics),
        sets_model=bool(analysis.sets_model),
        plan_requested=analysis.plan_requested,
        linker_requested=analysis.linker_requested,
        output_stores=tuple(str(store) for store in analysis.output_stores),
        explicit_project_identity=_optional_text(analysis.explicit_project_identity),
        step_count=int(getattr(analysis, "step_count", 0) or 0),
        fork_count=int(getattr(analysis, "fork_count", 0) or 0),
    )


def _accepts_allow_swarms(fn: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "allow_swarms" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _sase_block_allow_swarms_supported() -> bool:
    try:
        from sase.macro.sase_block import analyze_sase_block
    except ImportError:
        return False
    return _accepts_allow_swarms(analyze_sase_block)


def _sase_block_binding_present() -> bool:
    """True when the installed sase and its Rust core both expose the analyzer."""
    try:
        from sase.core.rust import optional_rust_binding
        from sase.macro.sase_block import analyze_sase_block  # noqa: F401
    except ImportError:
        return False
    return optional_rust_binding("analyze_sase_block") is not None


class SaseBlockAnalyzerImpl:
    """:class:`SaseBlockAnalyzer` over ``sase.macro.sase_block.analyze_sase_block``.

    sase is imported on the first call, never at module import. A sase without
    the analyzer raises :class:`SaseBlockAnalyzerUnavailableError`; any other
    failure is a :class:`SaseApiError` that never echoes block text.
    """

    @property
    def swarm_planner(self) -> TaskSwarmPlanner:
        """The planner of the same sase, for a block that starts several agents."""
        return TaskSwarmPlannerImpl()

    def analyze(
        self,
        text: str,
        *,
        project: str | None = None,
        include_macros: bool = True,
        project_targets: Sequence[Mapping[str, Any]] | None = None,
        macros: Any | None = None,
        allow_swarms: bool = False,
    ) -> SaseBlockAnalysisFacts:
        try:
            from sase.macro.sase_block import analyze_sase_block
        except ImportError as exc:
            raise SaseBlockAnalyzerUnavailableError("analyze_sase_block", exc) from exc
        kwargs: dict[str, Any] = {
            "project": project,
            "include_macros": include_macros,
            "project_targets": project_targets,
            "macros": macros,
        }
        if allow_swarms and _accepts_allow_swarms(analyze_sase_block):
            kwargs["allow_swarms"] = True
        try:
            analysis = analyze_sase_block(text, **kwargs)
        except ImportError as exc:
            raise SaseBlockAnalyzerUnavailableError("analyze_sase_block", exc) from exc
        except AttributeError as exc:
            if not _sase_block_binding_present():
                raise SaseBlockAnalyzerUnavailableError(
                    "analyze_sase_block", exc
                ) from exc
            raise SaseApiError("analyze_sase_block", exc) from exc
        except Exception as exc:
            raise SaseApiError("analyze_sase_block", exc) from exc
        try:
            return _copy_analysis(analysis)
        except Exception as exc:
            raise SaseApiError("analyze_sase_block", exc) from exc


@dataclass(frozen=True)
class SaseBlockCall:
    """One :meth:`FakeSaseBlockAnalyzer.analyze` call, as a test sees it."""

    text: str = field(repr=False)
    project: str | None
    include_macros: bool
    project_targets: tuple[Mapping[str, Any], ...] | None
    allow_swarms: bool = False


@dataclass
class FakeSaseBlockAnalyzer:
    """In-memory :class:`SaseBlockAnalyzer` for unit tests.

    ``results`` answers an effective-project pass by exact block text and
    ``discovery`` a ``include_macros=False`` pass (falling back to
    ``results``); any other text gets ``default``. ``unavailable`` raises
    :class:`SaseBlockAnalyzerUnavailableError`, ``failure`` a :class:`SaseApiError`.
    """

    default: SaseBlockAnalysisFacts = field(default_factory=SaseBlockAnalysisFacts)
    results: dict[str, SaseBlockAnalysisFacts] = field(default_factory=dict)
    discovery: dict[str, SaseBlockAnalysisFacts] = field(default_factory=dict)
    unavailable: bool = False
    failure: BaseException | None = None
    calls: list[SaseBlockCall] = field(default_factory=list)
    #: Plans the blocks that start several agents, as the same sase would.
    swarm_planner: TaskSwarmPlanner | None = None

    def analyze(
        self,
        text: str,
        *,
        project: str | None = None,
        include_macros: bool = True,
        project_targets: Sequence[Mapping[str, Any]] | None = None,
        macros: Any | None = None,
        allow_swarms: bool = False,
    ) -> SaseBlockAnalysisFacts:
        self.calls.append(
            SaseBlockCall(
                text=text,
                project=project,
                include_macros=include_macros,
                project_targets=(
                    tuple(project_targets) if project_targets is not None else None
                ),
                allow_swarms=allow_swarms,
            )
        )
        if self.unavailable:
            raise SaseBlockAnalyzerUnavailableError("analyze_sase_block")
        if self.failure is not None:
            raise SaseApiError("analyze_sase_block", self.failure)
        if not include_macros and text in self.discovery:
            return self.discovery[text]
        return self.results.get(text, self.default)


@dataclass(frozen=True)
class SaseBlockSupport:
    """Whether the installed sase can statically analyze ``sase`` blocks."""

    available: bool

    @property
    def ready(self) -> bool:
        return self.available


def detect_sase_block_support(
    *, has_analyzer: Callable[[], bool] | None = None
) -> SaseBlockSupport:
    """Feature-detect ``sase.macro.sase_block.analyze_sase_block``.

    Probes the import and the Rust core binding without running an analysis.
    """
    return SaseBlockSupport(available=(has_analyzer or _sase_block_binding_present)())


# --------------------------------------------------------------------------- #
# Task swarm planning
# --------------------------------------------------------------------------- #


class TaskSwarmPlannerUnavailableError(SaseApiError):
    """The installed sase has no ``sase.bead.task_swarm_plan`` planner."""


@dataclass(frozen=True)
class TaskSwarmAgentFacts:
    """One agent of a planned task swarm (no sase types, no prompt text)."""

    name: str
    full_name: str
    step: int
    model: str | None = None
    waits_for: tuple[str, ...] = ()
    external_waits: tuple[str, ...] = ()
    saves_diff: bool = False
    #: Writes a plan for the owner to compare, and proposes none.
    drafts_plan: bool = False


@dataclass(frozen=True)
class TaskSwarmRefusalFacts:
    """Why a block cannot start as a swarm. Never carries ``detail``."""

    code: str
    message: str


@dataclass(frozen=True)
class TaskSwarmPlanFacts:
    """``sase.bead.task_swarm_types.TaskSwarmPlan`` without any sase type."""

    bead_id: str
    agents: tuple[TaskSwarmAgentFacts, ...] = ()
    owner: str | None = None
    owner_added: bool = False
    #: The owner proposes a plan before anyone does the work.
    plans: bool = False
    #: Every store that any of the agents can write to.
    output_stores: tuple[str, ...] = ()
    #: The same for every bead ID, so a draft can carry it.
    fingerprint: str = ""
    refusal: TaskSwarmRefusalFacts | None = None

    @property
    def owner_name(self) -> str | None:
        """The owner's short name (without the bead ID prefix)."""
        if self.owner is None:
            return None
        for agent in self.agents:
            if agent.full_name == self.owner:
                return agent.name
        prefix = f"{self.bead_id}."
        return self.owner.removeprefix(prefix) if self.bead_id else self.owner


class TaskSwarmPlanner(Protocol):
    """Read-only planning of a multi-agent ``sase`` block (starts nothing)."""

    def plan(
        self, block: str, *, bead_id: str, project: str, size: str | None = None
    ) -> TaskSwarmPlanFacts | None: ...


def _copy_swarm_agent(agent: Any) -> TaskSwarmAgentFacts:
    return TaskSwarmAgentFacts(
        name=str(agent.name),
        full_name=str(agent.full_name),
        step=int(agent.step),
        model=_optional_text(agent.model),
        waits_for=tuple(str(item) for item in (agent.waits_for or ())),
        external_waits=tuple(str(item) for item in (agent.external_waits or ())),
        saves_diff=bool(agent.saves_diff),
        drafts_plan=bool(agent.drafts_plan),
    )


def _copy_swarm_plan(plan: Any) -> TaskSwarmPlanFacts:
    refusal = plan.refusal
    return TaskSwarmPlanFacts(
        bead_id=str(plan.bead_id),
        agents=tuple(_copy_swarm_agent(agent) for agent in (plan.agents or ())),
        owner=_optional_text(plan.owner),
        owner_added=bool(plan.owner_added),
        plans=bool(plan.plans),
        output_stores=tuple(str(store) for store in (plan.output_stores or ())),
        fingerprint=str(plan.fingerprint or ""),
        refusal=(
            None
            if refusal is None
            else TaskSwarmRefusalFacts(
                code=str(refusal.code),
                message=str(refusal.message),
            )
        ),
    )


def _task_swarm_planner_present() -> bool:
    """True when the installed sase exposes ``plan_task_swarm`` and its core."""
    try:
        from sase.bead.task_swarm_plan import plan_task_swarm
        from sase.core.rust import optional_rust_binding
    except ImportError:
        return False
    return (
        # The first planner had no land agent, and did not say who plans.
        "size" in inspect.signature(plan_task_swarm).parameters
        and optional_rust_binding("analyze_swarm_shape") is not None
        and _sase_block_allow_swarms_supported()
        # A swarm that nobody can follow must not launch.
        and task_swarm_lookup_present()
    )


class TaskSwarmPlannerImpl:
    """:class:`TaskSwarmPlanner` over ``sase.bead.task_swarm_plan.plan_task_swarm``.

    sase is imported on the first call, never at module import. A sase without
    the planner or its core binding raises :class:`TaskSwarmPlannerUnavailableError`;
    any other failure is a :class:`SaseApiError` that never echoes block text.
    """

    def plan(
        self, block: str, *, bead_id: str, project: str, size: str | None = None
    ) -> TaskSwarmPlanFacts | None:
        try:
            from sase.bead.task_swarm_plan import plan_task_swarm
        except ImportError as exc:
            raise TaskSwarmPlannerUnavailableError("plan_task_swarm", exc) from exc
        try:
            planned = plan_task_swarm(
                block, bead_id=bead_id, project=project, size=size
            )
        except ImportError as exc:
            raise TaskSwarmPlannerUnavailableError("plan_task_swarm", exc) from exc
        except (AttributeError, TypeError) as exc:
            if not _task_swarm_planner_present():
                raise TaskSwarmPlannerUnavailableError("plan_task_swarm", exc) from exc
            raise SaseApiError("plan_task_swarm", exc) from exc
        except Exception as exc:
            raise SaseApiError("plan_task_swarm", exc) from exc
        if planned is None:
            return None
        try:
            return _copy_swarm_plan(planned)
        except Exception as exc:
            raise SaseApiError("plan_task_swarm", exc) from exc


@dataclass(frozen=True)
class TaskSwarmCall:
    """One :meth:`FakeTaskSwarmPlanner.plan` call, as a test sees it."""

    block: str = field(repr=False)
    bead_id: str
    project: str
    size: str | None = None


@dataclass
class FakeTaskSwarmPlanner:
    """In-memory :class:`TaskSwarmPlanner` for unit tests."""

    default: TaskSwarmPlanFacts | None = None
    results: dict[str, TaskSwarmPlanFacts | None] = field(default_factory=dict)
    unavailable: bool = False
    failure: BaseException | None = None
    calls: list[TaskSwarmCall] = field(default_factory=list)

    def plan(
        self, block: str, *, bead_id: str, project: str, size: str | None = None
    ) -> TaskSwarmPlanFacts | None:
        self.calls.append(
            TaskSwarmCall(block=block, bead_id=bead_id, project=project, size=size)
        )
        if self.unavailable:
            raise TaskSwarmPlannerUnavailableError("plan_task_swarm")
        if self.failure is not None:
            raise SaseApiError("plan_task_swarm", self.failure)
        return self.results.get(block, self.default)


@dataclass(frozen=True)
class TaskSwarmSupport:
    """Whether the installed sase can plan multi-agent ``sase`` blocks."""

    available: bool

    @property
    def ready(self) -> bool:
        return self.available


def detect_task_swarm_support(
    *, has_planner: Callable[[], bool] | None = None
) -> TaskSwarmSupport:
    """Feature-detect ``sase.bead.task_swarm_plan.plan_task_swarm``."""
    return TaskSwarmSupport(available=(has_planner or _task_swarm_planner_present)())


def swarm_owner_refusal(
    bead_id: str, *, env: Mapping[str, str] | None = None
) -> str | None:
    """Why the calling run may not return ``bead_id``, or ``None`` when it may.

    Only a member of a task swarm that does not own the bead gets a reason. A sase
    without the check launches no such swarm.
    """
    try:
        from sase.bead.swarm_owner import swarm_owner_refusal as refusal_of
    except ImportError:
        return None
    try:
        return refusal_of(bead_id, env=env)
    except Exception as exc:
        raise SaseApiError("swarm_owner_refusal", exc) from exc


@dataclass(frozen=True)
class ModelCheck:
    """What the installed sase says about one configured model value."""

    #: ``None`` when this sase cannot classify a model, so nothing was checked.
    known: bool | None
    #: sase's own explanation of an unknown model.
    message: str = ""


def check_model(value: str, *, name: str) -> ModelCheck:
    """Ask sase's launch-time classifier whether ``value`` names a model.

    ``name`` is the config key sase quotes in its message. Never raises: a
    sase that cannot answer reports ``known=None``.
    """
    try:
        from sase.core.rust import require_rust_binding
        from sase.llm_provider.model_validity import model_validity_snapshot

        result = require_rust_binding("classify_model_value")(
            {"name": name, "value": value, "snapshot": model_validity_snapshot()}
        )
        known = bool(result["ok"])
        message = str(result.get("message") or "")
    except Exception:
        return ModelCheck(known=None)
    if known:
        return ModelCheck(known=True)
    return ModelCheck(known=False, message=message or f"unknown model {value!r}")


__all__ = [
    "ADMISSION_INTAKES",
    "ADMISSION_VIA",
    "BRIDGE_BY",
    "CANCELED_RESOLUTION",
    "CLOSE_NEVER",
    "CLOSE_WHEN_DONE",
    "CREATION_REASON",
    "DRAFT_AUTHOR",
    "DRAFT_WORKFLOW",
    "GATE_KIND",
    "GATE_SOURCE",
    "INDEX_READS",
    "INVERSE_RELATIONS",
    "LATE_LINKS_LEAD",
    "LAUNCH_ORIGIN",
    "LINKED_COPIES_LEAD",
    "LINK_REASON_CHARS",
    "NEW_FILES_LEAD",
    "NOTIFY_SENDER",
    "PENDING_QUESTION_FILE",
    "READY_STATUS",
    "READ_COUNT_KEYS",
    "RELATED_RELATION",
    "STORES_FAILED",
    "STORES_OPENED",
    "WAITING_FILE",
    "Admission",
    "AgentLookup",
    "Agents",
    "BeadCancels",
    "BeadDraft",
    "BeadDraftLink",
    "BeadRecord",
    "BeadReturnFacts",
    "BeadTakeoverRefused",
    "Beads",
    "CanceledWork",
    "DraftResult",
    "FakeAdmission",
    "FakeResearchClan",
    "FakeSaseBlockAnalyzer",
    "FakeTaskSwarmPlanner",
    "FakeTaskSwarms",
    "FieldProblemError",
    "FollowerRecord",
    "GateRef",
    "GateState",
    "Gates",
    "HostCompletionLookup",
    "HostCompletionRecord",
    "LateLinks",
    "LateResult",
    "LaunchAck",
    "Launcher",
    "LocalBeads",
    "LookupUnavailable",
    "ModelCheck",
    "NamedAgentRecord",
    "NamedBead",
    "NoteRead",
    "NotesByBead",
    "NotesCopied",
    "Notifier",
    "PlanBeadState",
    "PlanBeadTarget",
    "PlanResolver",
    "PlanTargetFacts",
    "ResearchClanLookup",
    "ResearchClanRecord",
    "ResearchReportFacts",
    "RunReads",
    "RunningBeadClaimer",
    "RunningClaimOutcome",
    "SaseAdmission",
    "SaseAgents",
    "SaseApiError",
    "SaseBeadCancels",
    "SaseBeads",
    "SaseBlockAnalysisDiagnostic",
    "SaseBlockAnalysisFacts",
    "SaseBlockAnalyzer",
    "SaseBlockAnalyzerImpl",
    "SaseBlockAnalyzerUnavailableError",
    "SaseBlockArgFacts",
    "SaseBlockCall",
    "SaseBlockDirectiveFacts",
    "SaseBlockMacroFacts",
    "SaseBlockProjectRefFacts",
    "SaseBlockSupport",
    "SaseBlockTaskDispatchFacts",
    "SaseGates",
    "SaseHostCompletion",
    "SaseLauncher",
    "SaseNotifier",
    "SasePlanResolver",
    "SaseResearchClan",
    "SaseRunningBeadClaimer",
    "SaseTaskSwarms",
    "SeenAgent",
    "StoreOpener",
    "StoredAttachment",
    "TaskImageErrors",
    "TaskSwarmAgentFacts",
    "TaskSwarmCall",
    "TaskSwarmLookup",
    "TaskSwarmMemberRecord",
    "TaskSwarmPlanFacts",
    "TaskSwarmPlanner",
    "TaskSwarmPlannerImpl",
    "TaskSwarmPlannerUnavailableError",
    "TaskSwarmRecord",
    "TaskSwarmRefusalFacts",
    "TaskSwarmSupport",
    "TaskUpdate",
    "TaskUpdated",
    "TurnBeadConflictError",
    "WorksOn",
    "add_late_links_in_store",
    "agent_task_attachment_import_available",
    "agent_task_image_import_available",
    "all_issues_in_store",
    "assign_in_progress_in_store",
    "attach_in_store",
    "bead_attach_available",
    "bead_cancel_available",
    "bead_in_store",
    "bead_prefix",
    "bead_project_keys",
    "bind_turn_bead",
    "bob_field_problems",
    "cancel_in_store",
    "canceled_work",
    "check_model",
    "close_in_store",
    "complete_verified_research_in_store",
    "confirm_prepared_task_attachment",
    "confirm_prepared_task_image",
    "contributions_available",
    "copy_notes_in_store",
    "detect_sase_block_support",
    "detect_task_swarm_support",
    "draft_bead",
    "draft_in_store",
    "draft_manifest_matches",
    "find_bead",
    "followers_of",
    "gate_state",
    "issue_tree_in_store",
    "issues_in_store",
    "live_updates_on",
    "machine_name",
    "machine_store",
    "named_bead_in_store",
    "note_reads_in_store",
    "prepare_agent_task_attachment_import",
    "prepare_agent_task_image_import",
    "prepare_task_attachment_import",
    "prepare_task_image_import",
    "ready_in_store",
    "remind_done_in_store",
    "same_agent_owner",
    "swarm_owner_refusal",
    "task_attachment_import_available",
    "task_attachment_source_provenance",
    "task_image_errors",
    "task_image_source_provenance",
    "task_swarm_lookup_present",
    "task_type_sections_available",
    "task_updates_available",
    "update_task_in_store",
    "upload_prepared_task_attachment",
    "upload_prepared_task_image",
    "validate_gate_spec",
]
