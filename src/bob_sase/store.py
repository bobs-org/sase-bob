"""Complete, retryable Bob bead creation with task attachments.

The snapshot phase builds a shared :class:`~bob_sase.draft.TaskProjection`
(quoted notes plus one manifest entry per distinct attachment). This module turns
that frozen projection into a :class:`~bob_sase.sase_api.BeadDraft` with an
initial note and an ``initial_attachments`` manifest, uploads every byte
outside any bead lock, and creates the bead once with those attachments.

The dispatch phase connects this preparation to ``Drafter._draft`` and
``Reactor._draft_redo``. Live first-draft and redo both use
:func:`~bob_sase.draft.prepare_bead_projection` plus this module. Every
helper here is side-effect free except the explicit ``upload`` and
``create`` steps, so dispatch can:

- preflight dedupe and ownership before any side effect (lookup-only),
- prepare and validate the whole set before uploading any byte,
- recheck the live task, destination, and exposure before export and again
  before upload,
- upload outside the write lock, then repeat the external-ref check under
  ``bead_store_mutation`` and use the single create with initial
  attachments,
- retain the existing machine lease, commit, relocation, publish, and
  convergence path.

Retries reuse the frozen matching draft and content-addressed uploads.
Recovered manifests compare by name, digest, size, and audience, including
when a file changed under the same path. Bytes are verified in the
destination before a recovered draft is claimed. Conflicts hold without
rewriting another generation. Transient errors retry on the same
reservation; permanent failures surface a safe reason with documented
recovery. An incomplete mirror is never claimed or launched.

Copies of linked tasks (:func:`with_linked_copies`) are the exception to all of that.
They go up after the task's own files, a failed one is only left out, and recovery never
looks at them.

Error messages never carry vault text, file names, or attachment bytes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import Any, Final, Literal, Protocol, cast

from bob_sase.draft import ProjectedAttachment, TaskProjection
from bob_sase.linked_copies import LinkedCopy
from bob_sase.linked_section import render_linked_tasks
from bob_sase.linked_tasks import LinkedTasks, TimeBudget
from bob_sase.mirror import HOLD_MESSAGES
from bob_sase.sase_api import (
    BeadDraft,
    BeadRecord,
    SaseApiError,
    StoredAttachment,
    draft_manifest_matches,
)
from bob_sase.task_types import LINKED_TASKS_FIELD

#: Safe reasons the store adapter surfaces; each names documented recovery.
#: Transient reasons retry on the same reservation; permanent reasons hold.
TRANSIENT_REASONS: Final = frozenset(
    {
        "upload_incomplete",
        "store_unavailable",
        "destination_changed",
    }
)

#: Permanent reasons hold the request with a safe, actionable fix.
PERMANENT_REASONS: Final = frozenset(
    {
        *HOLD_MESSAGES,
        "attachment_capability",
        "image_capability",
        "manifest_mismatch",
        "conflicting_generation",
        "image_refused",
        "store_unknown",
        "not_dispatchable",
        "unpublished_bytes",
    }
)


class StoreError(Exception):
    """A store preparation failure with a safe reason and retry guidance."""

    def __init__(self, reason: str, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.reason = reason
        self.transient = transient


class Uploader(Protocol):
    """Synchronous attachment upload outside any bead lock."""

    def prepare(
        self,
        *,
        data: bytes,
        candidate_name: str,
        visibility: str,
        source_path: str | None = None,
        expected_kind: str = "image",
    ) -> Mapping[str, Any]:
        """Validate one attachment and return its ``initial_attachments`` wire."""
        ...

    def upload(self, wire: Mapping[str, Any]) -> None:
        """Upload one prepared wire; raise on any incomplete write."""
        ...

    def verify(self, wire: Mapping[str, Any]) -> bool:
        """True when the wire's bytes are already in the destination store."""
        ...


@dataclass(frozen=True)
class CopyPlan:
    """The files that will copy a bead's linked tasks. Making one touches no store."""

    linked: LinkedTasks
    copies: tuple[LinkedCopy, ...]
    #: What this pass may still spend uploading them.
    budget: TimeBudget
    #: The bead's own attachment store, built only when a file is about to go there.
    uploader: Callable[[], Uploader] = field(repr=False)
    #: Who can read the bead store now.
    audience: Callable[[], str] = field(repr=False)


@dataclass(frozen=True)
class PreparedMirror:
    """A validated bead draft plus the wires its creation will attach.

    ``visibility`` is the audience every wire carries. ``store_visibility``
    is the bead-store visibility captured at preparation, compared on recheck.
    Dispatch and claim use the store-selected visibility for both.
    """

    draft: BeadDraft
    wires: tuple[Mapping[str, Any], ...] = ()
    visibility: str = "private"
    store_visibility: str = "private"
    #: Linked tasks to copy onto the bead, when there are any.
    copy_plan: CopyPlan | None = None


@dataclass
class MemoryUploader:
    """Content-addressed in-memory uploader for tests and dry runs."""

    stored: dict[str, bytes] = field(default_factory=dict)
    fail_uploads: int = 0
    fail_verify: bool = False
    fail_verify_names: set[str] = field(default_factory=set)
    uploads: int = 0

    def prepare(
        self,
        *,
        data: bytes,
        candidate_name: str,
        visibility: str,
        source_path: str | None = None,
        expected_kind: str = "image",
    ) -> Mapping[str, Any]:
        import hashlib

        if visibility not in ("public", "private"):
            raise StoreError(
                "image_refused", "attachment audience refused", transient=False
            )
        digest = hashlib.sha256(data).hexdigest()
        wire: dict[str, Any] = {
            "name": candidate_name,
            "sha256": digest,
            "size_bytes": len(data),
            "mime_type": "application/octet-stream",
            "visibility": visibility,
        }
        return wire

    def upload(self, wire: Mapping[str, Any]) -> None:
        if self.fail_uploads > 0:
            self.fail_uploads -= 1
            raise StoreError(
                "upload_incomplete", "attachment upload incomplete", transient=True
            )
        import hashlib

        digest = str(wire.get("sha256", ""))
        # Content-addressed: an identical digest never uploads twice.
        if digest in self.stored:
            return
        # Tests seed ``stored`` by digest; synthesize deterministic bytes so
        # a changed file under the same name still changes the digest.
        self.stored[digest] = hashlib.sha256(digest.encode()).digest()
        self.uploads += 1

    def verify(self, wire: Mapping[str, Any]) -> bool:
        if self.fail_verify or str(wire.get("name", "")) in self.fail_verify_names:
            return False
        return str(wire.get("sha256", "")) in self.stored


def manifest_from_projection(
    projection: TaskProjection,
    *,
    visibility: str,
    uploader: Uploader,
    store_visibility: str | None = None,
) -> PreparedMirror:
    """Build the frozen draft manifest without uploading any bytes.

    Every attachment is validated up front; a single refusal fails the whole set
    before any upload. Repeated bytes reuse one name and keep every note
    reference. Text-only projections stay byte-free with no note.
    ``visibility`` is the audience written on every wire. ``store_visibility``
    is the bead-store visibility captured now; dispatch and claim use the same
    selected value for both.
    """
    if visibility not in ("public", "private"):
        raise StoreError(
            "image_refused", "attachment audience refused", transient=False
        )
    captured_store = visibility if store_visibility is None else store_visibility
    if captured_store not in ("public", "private"):
        raise StoreError("store_unknown", "destination visibility is unknown")
    if not projection.manifest:
        return PreparedMirror(
            draft=_draft_with(projection, None, ()),
            wires=(),
            visibility=visibility,
            store_visibility=captured_store,
        )
    if projection.initial_note is None:
        raise StoreError(
            "image_refused", "attachment mirror needs a generated note", transient=False
        )
    wires: list[Mapping[str, Any]] = []
    seen: dict[str, Mapping[str, Any]] = {}
    for item in projection.manifest:
        if item.sha256 in seen:
            continue
        try:
            wire = uploader.prepare(
                data=item.data,
                candidate_name=item.name,
                visibility=visibility,
                source_path=item.source_paths[0] if item.source_paths else None,
                expected_kind=item.kind,
            )
        except StoreError:
            raise
        except Exception as exc:
            raise StoreError(
                "image_refused", "attachment validation refused", transient=False
            ) from exc
        _check_wire(item, wire, visibility)
        # Repeated bytes can occur at multiple source paths. Check each path
        # locally before accepting the shared payload for publication.
        for source_path in item.source_paths[1:]:
            checked = uploader.prepare(
                data=item.data,
                candidate_name=item.name,
                visibility=visibility,
                source_path=source_path,
                expected_kind=item.kind,
            )
            _check_wire(item, checked, visibility)
            if dict(checked) != dict(wire):
                raise StoreError(
                    "manifest_mismatch",
                    "repeated attachment source produced a conflicting descriptor",
                    transient=False,
                )
        seen[item.sha256] = wire
        wires.append(wire)
    # Every generated token must survive in the note; otherwise the create
    # would attach bytes no reader can reach.
    note = projection.initial_note
    for wire in wires:
        token = f"@attachment:{wire.get('name', '')}"
        if token not in note:
            raise StoreError(
                "image_refused", "generated note misses an attachment", transient=False
            )
    return PreparedMirror(
        draft=_draft_with(projection, note, tuple(wires)),
        wires=tuple(wires),
        visibility=visibility,
        store_visibility=captured_store,
    )


def _draft_with(
    projection: TaskProjection,
    note: str | None,
    wires: tuple[Mapping[str, Any], ...],
) -> BeadDraft:
    """A placeholder draft carrying the frozen note and manifest.

    Dispatch fills title, description, external_ref, fields, size, and
    lineage from the live request; the note and manifest stay frozen so a
    retry never rewrites another generation's bytes.
    """
    return BeadDraft(
        title="",
        description="",
        external_ref="",
        fields={},
        initial_note=note,
        attachments=wires,
    )


def _check_wire(
    item: ProjectedAttachment | LinkedCopy, wire: Mapping[str, Any], visibility: str
) -> None:
    """Fail closed when a prepared wire does not describe its attachment."""
    if str(wire.get("name", "")) != item.name:
        raise StoreError(
            "image_refused", "attachment descriptor refused", transient=False
        )
    if str(wire.get("sha256", "")) != item.sha256:
        raise StoreError(
            "manifest_mismatch", "attachment bytes changed under task", transient=False
        )
    try:
        size = int(wire.get("size_bytes", -1))
    except (TypeError, ValueError):
        raise StoreError(
            "image_refused", "attachment descriptor refused", transient=False
        ) from None
    if size != item.size:
        raise StoreError(
            "manifest_mismatch", "attachment bytes changed under task", transient=False
        )
    if str(wire.get("visibility", "")) != visibility:
        raise StoreError(
            "image_refused", "attachment audience refused", transient=False
        )


def upload_all(prepared: PreparedMirror, *, uploader: Uploader) -> None:
    """Upload every wire outside any bead lock.

    Content-addressed uploads skip bytes already verified in the destination.
    A transient failure leaves the reservation for the next tick; a missing
    verification after upload is permanent so dispatch never claims an
    incomplete mirror.
    """
    for wire in prepared.wires:
        _upload_confirmed(wire, uploader)


def _upload_confirmed(wire: Mapping[str, Any], uploader: Uploader) -> None:
    """Upload one wire unless its bytes are there, and confirm that they arrived."""
    try:
        if uploader.verify(wire):
            return
    except StoreError:
        raise
    except Exception as exc:
        raise StoreError(
            "store_unavailable", "attachment store unavailable", transient=True
        ) from exc
    try:
        uploader.upload(wire)
    except StoreError:
        raise
    except Exception as exc:
        raise StoreError(
            "upload_incomplete", "attachment upload incomplete", transient=True
        ) from exc
    try:
        verified = uploader.verify(wire)
    except StoreError:
        raise
    except Exception as exc:
        raise StoreError(
            "store_unavailable", "attachment store unavailable", transient=True
        ) from exc
    if not verified:
        raise StoreError(
            "unpublished_bytes",
            "attachment bytes missing after upload",
            transient=False,
        )


def with_linked_copies(draft: BeadDraft, prepared: PreparedMirror) -> BeadDraft:
    """``draft`` with a file for each linked task that can be copied. Never raises.

    Call it when nothing is left but to create the bead. Only a file that arrived is
    named in its row. One that is refused, fails, or comes after the time is spent is
    left out, and its row keeps saying so. An older sase without the Linked Tasks
    section gets no files: no row could name them.
    """
    plan = prepared.copy_plan
    if plan is None or LINKED_TASKS_FIELD not in draft.fields:
        return draft
    wires = upload_copies(plan, prepared.visibility)
    files = {locator: str(wire["name"]) for locator, wire in wires.items()}
    section = render_linked_tasks(plan.linked, files).text
    if not wires or section is None:
        return draft
    return replace(
        draft,
        fields={**draft.fields, LINKED_TASKS_FIELD: section},
        copies=tuple(wires.values()),
    )


def upload_copies(plan: CopyPlan, visibility: str) -> dict[str, Mapping[str, Any]]:
    """The wire of each copy that arrived, by its task's locator. Never raises.

    Nothing goes up unless the store's audience is still ``visibility``.
    """
    wires: dict[str, Mapping[str, Any]] = {}
    try:
        if plan.audience() != visibility:
            return wires
        uploader = plan.uploader()
    except Exception:
        return wires
    for copy in plan.copies:
        if plan.budget.spent:
            break
        with suppress(Exception), plan.budget.step():
            try:
                wire = _prepare_copy(uploader, copy, visibility)
            except StoreError as error:
                if (
                    copy.fallback is None
                    or error.transient
                    or error.reason not in {"image_refused", "attachment_too_large"}
                ):
                    continue
                # Re-run the same validation and secret scan on the plain copy.
                copy = replace(copy, data=copy.fallback, fallback=None)
                wire = _prepare_copy(uploader, copy, visibility)
            _check_wire(copy, wire, visibility)
            _upload_confirmed(wire, uploader)
            wires[copy.locator] = wire
    return wires


def _prepare_copy(
    uploader: Uploader, copy: LinkedCopy, visibility: str
) -> Mapping[str, Any]:
    return uploader.prepare(
        data=copy.data,
        candidate_name=copy.name,
        visibility=visibility,
        expected_kind="text",
    )


def recovered_draft_matches(draft: BeadDraft, record: BeadRecord) -> bool:
    """True when a stored bead is this frozen draft's own recovery.

    Compares by name, digest, size, MIME type, and audience, including when a file
    changed under the same path. Callers hold anything else without
    rewriting another generation.
    """
    return draft.works_on == record.works_on and draft_manifest_matches(draft, record)


def verify_recovered(record: BeadRecord, *, uploader: Uploader) -> bool:
    """True when every recovered attachment's bytes are in the destination."""
    if not record.initial_attachments:
        return not record.attachments
    for stored in record.initial_attachments:
        if not stored.mime_type.strip():
            return False
        wire = _wire_from_stored(stored)
        try:
            if not uploader.verify(wire):
                return False
        except Exception:
            return False
    return True


def _wire_from_stored(stored: StoredAttachment) -> Mapping[str, Any]:
    return {
        "name": stored.name,
        "sha256": stored.sha256,
        "size_bytes": stored.size_bytes,
        "mime_type": stored.mime_type,
        "visibility": stored.visibility,
    }


def beads_store_fresh(directory: Any, project: Any) -> Any:
    """The actual destination ``beads`` store, resolved freshly.

    Uses the directory's fresh per-store resolution when it has one so a
    public primary, plans, or agents repo never publishes a private bead's
    attachments; otherwise keeps the mode-wide answer without inferring a missing
    sidecar from the primary.
    """
    resolve = getattr(directory, "beads_store", None)
    if callable(resolve):
        return resolve(project)
    return directory.visibility(project)


def _unverifiable_store(exc: BaseException) -> bool:
    message = str(exc).casefold()
    return "could not be verified" in message or "visibility is unknown" in message


def _map_prepare_error(exc: BaseException) -> StoreError:
    """Classify a SASE prepare failure without leaking vault paths or bytes."""
    from bob_sase import sase_api

    errors = sase_api.task_image_errors()
    if isinstance(exc, errors.validation):
        return StoreError(
            "image_refused", "attachment validation refused", transient=False
        )
    if isinstance(exc, errors.policy):
        if getattr(exc, "rule", "") == "over_cap":
            return StoreError(
                "attachment_too_large",
                HOLD_MESSAGES["attachment_too_large"],
                transient=False,
            )
        return StoreError(
            "image_refused", "attachment request refused", transient=False
        )
    if isinstance(exc, errors.store):
        if _unverifiable_store(exc):
            return StoreError(
                "store_unknown", "destination visibility is unknown", transient=False
            )
        return StoreError(
            "image_refused", "attachment request refused", transient=False
        )
    if isinstance(exc, errors.upload):
        return StoreError(
            "upload_incomplete", "attachment upload incomplete", transient=True
        )
    return StoreError(
        "store_unavailable", "attachment store unavailable", transient=True
    )


def _map_upload_error(exc: BaseException) -> StoreError:
    """Classify a SASE upload failure without leaking vault paths or bytes."""
    from bob_sase import sase_api

    errors = sase_api.task_image_errors()
    if isinstance(exc, errors.validation):
        return StoreError(
            "image_refused", "attachment validation refused", transient=False
        )
    if isinstance(exc, errors.policy):
        return StoreError(
            "image_refused", "attachment request refused", transient=False
        )
    if isinstance(exc, errors.store):
        if _unverifiable_store(exc):
            return StoreError(
                "store_unknown", "destination visibility is unknown", transient=False
            )
        return StoreError(
            "image_refused", "attachment request refused", transient=False
        )
    return StoreError(
        "upload_incomplete", "attachment upload incomplete", transient=True
    )


@dataclass
class _CachedSaseUploader:
    """Caches one prepared import per digest for upload and remote confirm."""

    destination_context: Any
    provenance: Any
    _prepared: dict[str, Any] = field(default_factory=dict, repr=False)

    def upload(self, wire: Mapping[str, Any]) -> None:
        from bob_sase import sase_api

        digest = str(wire.get("sha256", ""))
        prepared = self._prepared.get(digest)
        if prepared is None:
            raise StoreError(
                "image_refused", "attachment needs preparation first", transient=False
            )
        try:
            sase_api.upload_prepared_task_attachment(prepared)
        except Exception as exc:
            mapped = _map_upload_error(exc)
            raise mapped from exc

    def verify(self, wire: Mapping[str, Any]) -> bool:
        from bob_sase import sase_api

        digest = str(wire.get("sha256", ""))
        prepared = self._prepared.get(digest)
        if prepared is None:
            return False
        try:
            sase_api.confirm_prepared_task_attachment(prepared)
        except Exception:
            return False
        return True


@dataclass
class HostUploader(_CachedSaseUploader):
    """Synchronous host attachment upload bound to one destination.

    Delegates policy, CAS staging, placement, upload, and remote confirmation
    to SASE's verified task-attachment adapter through :mod:`bob_sase.sase_api`.
    This module never imports ``sase``.
    """

    def prepare(
        self,
        *,
        data: bytes,
        candidate_name: str,
        visibility: str,
        source_path: str | None = None,
        expected_kind: str = "image",
    ) -> Mapping[str, Any]:
        from io import BytesIO

        from bob_sase import sase_api

        if visibility not in ("public", "private"):
            raise StoreError(
                "image_refused", "attachment audience refused", transient=False
            )
        provenance = replace(
            self.provenance,
            candidate_name=candidate_name,
            destination=visibility,
            source_path=source_path,
        )
        try:
            prepared = sase_api.prepare_task_attachment_import(
                self.destination_context,
                provenance,
                BytesIO(data),
                expected_kind=expected_kind,
            )
        except Exception as exc:
            mapped = _map_prepare_error(exc)
            raise mapped from exc
        if prepared.visibility != visibility:
            raise StoreError(
                "image_refused", "attachment audience refused", transient=False
            )
        wire = dict(prepared.wire)
        self._prepared[str(wire.get("sha256", ""))] = prepared
        return wire


@dataclass
class AgentUploader(_CachedSaseUploader):
    """Synchronous agent upload bound to the bead store's audience.

    SASE's generalized agent entrypoint validates the caller and requested
    audience before the upload is staged.
    """

    def prepare(
        self,
        *,
        data: bytes,
        candidate_name: str,
        visibility: str,
        source_path: str | None = None,
        expected_kind: str = "image",
    ) -> Mapping[str, Any]:
        from io import BytesIO

        from bob_sase import sase_api

        if visibility not in ("public", "private"):
            raise StoreError(
                "image_refused", "attachment audience refused", transient=False
            )
        provenance = replace(
            self.provenance,
            candidate_name=candidate_name,
            destination=cast(Literal["public", "private"], visibility),
            source_path=source_path,
        )
        try:
            prepared = sase_api.prepare_agent_task_attachment_import(
                self.destination_context,
                provenance,
                BytesIO(data),
                expected_kind=expected_kind,
            )
        except Exception as exc:
            mapped = _map_prepare_error(exc)
            raise mapped from exc
        if prepared.visibility != visibility:
            raise StoreError(
                "image_refused", "attachment audience refused", transient=False
            )
        wire = dict(prepared.wire)
        if str(wire.get("visibility", "")) != visibility:
            raise StoreError(
                "image_refused", "attachment audience refused", transient=False
            )
        self._prepared[str(wire.get("sha256", ""))] = prepared
        return wire


def owner_authorizes_public(config: Any, project: Any) -> bool:
    """True when the owner explicitly opts into public output.

    Reads the same effective ``bob_sase.allow_public`` boolean as
    ``scan.qualify_exposure``: explicit ``True`` only, fail closed. A malformed
    ``private_sources`` never permits public writes, and no per-project list
    is consulted.
    """
    del project
    if getattr(config, "allow_public", False) is not True:
        return False
    for issue in getattr(config, "issues", ()):
        if "private_sources" in str(issue):
            return False
    return True


def _attachment_writer() -> str:
    from bob_sase import sase_api

    writer = sase_api.machine_name().strip()
    if not writer:
        raise StoreError(
            "image_refused", "configure the SASE writer with sase config init"
        )
    return writer


def host_uploader_for(project: Any, config: Any, visibility: str) -> HostUploader:
    """Build the host-mediated attachment writer for one destination."""
    from bob_sase import sase_api

    if visibility not in ("public", "private"):
        raise StoreError("store_unknown", "destination visibility is unknown")
    authorized = visibility == "private" or owner_authorizes_public(config, project)
    if not authorized:
        raise StoreError(
            "image_refused", "public attachment publication is not owner-authorized"
        )
    provenance = sase_api.task_attachment_source_provenance(
        caller="host",
        writer=_attachment_writer(),
        owner_authorized=authorized,
        destination=cast(Literal["public", "private"], visibility),
    )
    return HostUploader(project.key, provenance)


def agent_uploader_for(
    project: Any,
    visibility: str = "private",
    config: Any = None,
) -> AgentUploader:
    """Build the agent-mediated attachment writer for the bead-store audience."""
    from bob_sase import sase_api

    if visibility not in ("public", "private"):
        raise StoreError("store_unknown", "destination visibility is unknown")
    authorized = visibility == "private" or (
        config is not None and owner_authorizes_public(config, project)
    )
    if not authorized:
        raise StoreError(
            "image_refused", "public attachment publication is not owner-authorized"
        )
    provenance = sase_api.task_attachment_source_provenance(
        caller="agent",
        writer=_attachment_writer(),
        owner_authorized=True,
        destination=cast(Literal["public", "private"], visibility),
    )
    return AgentUploader(project.key, provenance)


def preflight_lookup(
    beads: Any, project_key: str, external_ref: str
) -> Sequence[BeadRecord]:
    """Lookup-only dedupe before any side effect; never writes."""
    try:
        found = beads.draft(project_key, external_ref, None)
    except SaseApiError:
        raise
    except Exception as exc:
        raise StoreError(
            "store_unavailable", "attachment store unavailable", transient=True
        ) from exc
    return tuple(found.matches)


__all__ = [
    "PERMANENT_REASONS",
    "TRANSIENT_REASONS",
    "AgentUploader",
    "CopyPlan",
    "HostUploader",
    "MemoryUploader",
    "PreparedMirror",
    "StoreError",
    "Uploader",
    "agent_uploader_for",
    "beads_store_fresh",
    "host_uploader_for",
    "manifest_from_projection",
    "owner_authorizes_public",
    "preflight_lookup",
    "recovered_draft_matches",
    "upload_all",
    "upload_copies",
    "verify_recovered",
    "with_linked_copies",
]
