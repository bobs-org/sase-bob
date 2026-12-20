"""Complete, retryable Bob bead creation with image attachments.

The snapshot phase builds a shared :class:`~bob_sase.draft.TaskProjection`
(quoted notes plus one manifest entry per distinct image). This module turns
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

Error messages never carry vault text, file names, or image bytes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final, Literal, Protocol, cast

from bob_sase.draft import ProjectedImage, TaskProjection
from bob_sase.mirror import HOLD_MESSAGES
from bob_sase.sase_api import (
    BeadDraft,
    BeadRecord,
    SaseApiError,
    StoredAttachment,
    draft_manifest_matches,
)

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
    """Synchronous image upload outside any bead lock, for tests and the host."""

    def prepare(
        self,
        *,
        data: bytes,
        candidate_name: str,
        visibility: str,
        source_path: str | None = None,
    ) -> Mapping[str, Any]:
        """Validate one image and return its ``initial_attachments`` wire."""
        ...

    def upload(self, wire: Mapping[str, Any]) -> None:
        """Upload one prepared wire; raise on any incomplete write."""
        ...

    def verify(self, wire: Mapping[str, Any]) -> bool:
        """True when the wire's bytes are already in the destination store."""
        ...


@dataclass(frozen=True)
class PreparedMirror:
    """A validated bead draft plus the wires its creation will attach.

    ``visibility`` is the image audience every wire carries. ``store_visibility``
    is the bead-store visibility captured at preparation, compared on recheck.
    Dispatch keeps the two equal; claim may attach private wires to a public
    bead store.
    """

    draft: BeadDraft
    wires: tuple[Mapping[str, Any], ...] = ()
    visibility: str = "private"
    store_visibility: str = "private"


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
    ) -> Mapping[str, Any]:
        import hashlib

        if visibility not in ("public", "private"):
            raise StoreError("image_refused", "image audience refused", transient=False)
        digest = hashlib.sha256(data).hexdigest()
        return {
            "name": candidate_name,
            "sha256": digest,
            "size_bytes": len(data),
            "mime_type": "image/png",
            "image": {"width": 8, "height": 6},
            "visibility": visibility,
        }

    def upload(self, wire: Mapping[str, Any]) -> None:
        if self.fail_uploads > 0:
            self.fail_uploads -= 1
            raise StoreError(
                "upload_incomplete", "image upload incomplete", transient=True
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

    Every image is validated up front; a single refusal fails the whole set
    before any upload. Repeated bytes reuse one name and keep every note
    reference. Text-only projections stay byte-free with no note.
    ``visibility`` is the image audience written on every wire.
    ``store_visibility`` is the bead-store visibility captured now; it defaults
    to the image audience (dispatch keeps the two equal).
    """
    if visibility not in ("public", "private"):
        raise StoreError("image_refused", "image audience refused", transient=False)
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
            "image_refused", "image task needs a generated note", transient=False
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
            )
        except StoreError:
            raise
        except Exception as exc:
            raise StoreError(
                "image_refused", "image validation refused", transient=False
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
            )
            _check_wire(item, checked, visibility)
            if dict(checked) != dict(wire):
                raise StoreError(
                    "manifest_mismatch",
                    "repeated image source produced a conflicting descriptor",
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
                "image_refused", "generated note misses an image", transient=False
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


def _check_wire(item: ProjectedImage, wire: Mapping[str, Any], visibility: str) -> None:
    """Fail closed when a prepared wire does not describe its image."""
    if str(wire.get("name", "")) != item.name:
        raise StoreError("image_refused", "image descriptor refused", transient=False)
    if str(wire.get("sha256", "")) != item.sha256:
        raise StoreError(
            "manifest_mismatch", "image bytes changed under task", transient=False
        )
    try:
        size = int(wire.get("size_bytes", -1))
    except (TypeError, ValueError):
        raise StoreError(
            "image_refused", "image descriptor refused", transient=False
        ) from None
    if size != item.size:
        raise StoreError(
            "manifest_mismatch", "image bytes changed under task", transient=False
        )
    if str(wire.get("visibility", "")) != visibility:
        raise StoreError("image_refused", "image audience refused", transient=False)


def upload_all(prepared: PreparedMirror, *, uploader: Uploader) -> None:
    """Upload every wire outside any bead lock.

    Content-addressed uploads skip bytes already verified in the destination.
    A transient failure leaves the reservation for the next tick; a missing
    verification after upload is permanent so dispatch never claims an
    incomplete mirror.
    """
    for wire in prepared.wires:
        try:
            if uploader.verify(wire):
                continue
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
                "upload_incomplete", "image upload incomplete", transient=True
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
                "image bytes missing after upload",
                transient=False,
            )


def recovered_draft_matches(draft: BeadDraft, record: BeadRecord) -> bool:
    """True when a stored bead is this frozen draft's own recovery.

    Compares by name, digest, size, and audience, including when a file
    changed under the same path. Callers hold anything else without
    rewriting another generation.
    """
    return draft_manifest_matches(draft, record)


def verify_recovered(record: BeadRecord, *, uploader: Uploader) -> bool:
    """True when every recovered attachment's bytes are in the destination."""
    for stored in record.attachments:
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
        "mime_type": stored.mime_type or "image/png",
        "visibility": stored.visibility,
    }


def beads_store_fresh(directory: Any, project: Any) -> Any:
    """The actual destination ``beads`` store, resolved freshly.

    Uses the directory's fresh per-store resolution when it has one so a
    public primary, plans, or agents repo never publishes a private bead's
    images; otherwise keeps the mode-wide answer without inferring a missing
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
        return StoreError("image_refused", "image validation refused", transient=False)
    if isinstance(exc, errors.policy):
        return StoreError("image_refused", "image request refused", transient=False)
    if isinstance(exc, errors.store):
        if _unverifiable_store(exc):
            return StoreError(
                "store_unknown", "destination visibility is unknown", transient=False
            )
        return StoreError("image_refused", "image request refused", transient=False)
    if isinstance(exc, errors.upload):
        return StoreError(
            "upload_incomplete", "image upload incomplete", transient=True
        )
    return StoreError(
        "store_unavailable", "attachment store unavailable", transient=True
    )


def _map_upload_error(exc: BaseException) -> StoreError:
    """Classify a SASE upload failure without leaking vault paths or bytes."""
    from bob_sase import sase_api

    errors = sase_api.task_image_errors()
    if isinstance(exc, errors.validation):
        return StoreError("image_refused", "image validation refused", transient=False)
    if isinstance(exc, errors.policy):
        return StoreError("image_refused", "image request refused", transient=False)
    if isinstance(exc, errors.store):
        if _unverifiable_store(exc):
            return StoreError(
                "store_unknown", "destination visibility is unknown", transient=False
            )
        return StoreError("image_refused", "image request refused", transient=False)
    return StoreError("upload_incomplete", "image upload incomplete", transient=True)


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
                "image_refused", "image needs preparation first", transient=False
            )
        try:
            sase_api.upload_prepared_task_image(prepared)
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
            sase_api.confirm_prepared_task_image(prepared)
        except Exception:
            return False
        return True


@dataclass
class HostUploader(_CachedSaseUploader):
    """Synchronous host upload bound to one destination and provenance.

    Delegates policy, CAS staging, placement, upload, and remote confirmation
    to the tested SASE task-image adapter through :mod:`bob_sase.sase_api`.
    This module never imports ``sase``.
    """

    def prepare(
        self,
        *,
        data: bytes,
        candidate_name: str,
        visibility: str,
        source_path: str | None = None,
    ) -> Mapping[str, Any]:
        from io import BytesIO

        from bob_sase import sase_api

        if visibility not in ("public", "private"):
            raise StoreError("image_refused", "image audience refused", transient=False)
        provenance = replace(
            self.provenance,
            candidate_name=candidate_name,
            destination=visibility,
            source_path=source_path,
        )
        try:
            prepared = sase_api.prepare_task_image_import(
                self.destination_context, provenance, BytesIO(data)
            )
        except Exception as exc:
            mapped = _map_prepare_error(exc)
            raise mapped from exc
        if prepared.visibility != visibility:
            raise StoreError("image_refused", "image audience refused", transient=False)
        wire = dict(prepared.wire)
        self._prepared[str(wire.get("sha256", ""))] = prepared
        return wire


@dataclass
class AgentUploader(_CachedSaseUploader):
    """Synchronous agent upload that can only write private wires.

    Uses :func:`bob_sase.sase_api.prepare_agent_task_image_import`. Requested
    audience, prepared visibility, and wire visibility must all be private.
    """

    def prepare(
        self,
        *,
        data: bytes,
        candidate_name: str,
        visibility: str,
        source_path: str | None = None,
    ) -> Mapping[str, Any]:
        from io import BytesIO

        from bob_sase import sase_api

        if visibility != "private":
            raise StoreError("image_refused", "image audience refused", transient=False)
        provenance = replace(
            self.provenance,
            candidate_name=candidate_name,
            destination="private",
            source_path=source_path,
        )
        try:
            prepared = sase_api.prepare_agent_task_image_import(
                self.destination_context, provenance, BytesIO(data)
            )
        except Exception as exc:
            mapped = _map_prepare_error(exc)
            raise mapped from exc
        if prepared.visibility != "private":
            raise StoreError("image_refused", "image audience refused", transient=False)
        wire = dict(prepared.wire)
        if str(wire.get("visibility", "")) != "private":
            raise StoreError("image_refused", "image audience refused", transient=False)
        self._prepared[str(wire.get("sha256", ""))] = prepared
        return wire


def owner_authorizes_public(config: Any, project: Any) -> bool:
    """True when the owner's ``public_ok`` enrolls this destination.

    The ``public_images = existing`` decision treats that enrollment as
    standing authorization for attached images; no second list is consulted.
    """
    public_ok = tuple(getattr(config, "public_ok", ()) or ())
    if not public_ok:
        return False
    answers_to = getattr(project, "answers_to", None)
    if callable(answers_to):
        return any(project.answers_to(name) for name in public_ok)
    key = str(getattr(project, "key", "") or "")
    name = str(getattr(project, "name", "") or "")
    return any(candidate in (key, name) for candidate in public_ok)


def host_uploader_for(project: Any, config: Any, visibility: str) -> HostUploader:
    """Build the host-mediated image writer for one canonical destination."""
    from bob_sase import sase_api

    if visibility not in ("public", "private"):
        raise StoreError("store_unknown", "destination visibility is unknown")
    authorized = visibility == "private" or owner_authorizes_public(config, project)
    if not authorized:
        raise StoreError(
            "image_refused", "public image publication is not owner-authorized"
        )
    provenance = sase_api.task_image_source_provenance(
        caller="host",
        writer=sase_api.machine_name(),
        owner_authorized=authorized,
        destination=cast(Literal["public", "private"], visibility),
    )
    return HostUploader(project.key, provenance)


def agent_uploader_for(project: Any) -> AgentUploader:
    """Build the agent-mediated private image writer for one destination."""
    from bob_sase import sase_api

    provenance = sase_api.task_image_source_provenance(
        caller="agent",
        writer=sase_api.machine_name(),
        owner_authorized=False,
        destination="private",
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
    "verify_recovered",
]
