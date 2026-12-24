"""Store phase: complete, retryable Bob beads with image attachments."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bob_sase.draft import ProjectedAttachment, TaskProjection
from bob_sase.intake import SaseDirectory
from bob_sase.mirror import MirrorRender
from bob_sase.sase_api import (
    BeadDraft,
    BeadRecord,
    FieldProblemError,
    SaseApiError,
    StoredAttachment,
    draft_manifest_matches,
)
from bob_sase.store import (
    AgentUploader,
    HostUploader,
    MemoryUploader,
    StoreError,
    agent_uploader_for,
    beads_store_fresh,
    host_uploader_for,
    manifest_from_projection,
    owner_authorizes_public,
    preflight_lookup,
    recovered_draft_matches,
    upload_all,
    verify_recovered,
)
from bob_sase.visibility import StoreVisibility


def _png(n: int = 64) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + bytes([n % 256]) * 32


def _projection(
    count: int = 1, *, note_text: str | None = None, data: bytes | None = None
) -> TaskProjection:
    worker = MirrorRender("T\n\nNotes:\n- a note")
    if count == 0:
        return TaskProjection(worker=worker)
    payload = data if data is not None else _png()
    images = tuple(
        ProjectedAttachment(
            name=f"image-{i + 1}.png",
            sha256=hashlib.sha256(payload + bytes([i])).hexdigest(),
            size=len(payload) + 1,
            kind="image",
            ext="png",
            data=payload + bytes([i]),
            indexes=(i + 1,),
        )
        for i in range(count)
    )
    note = note_text
    if note is None:
        note = "Attachments mirrored from the Bob task.\n\n" + "\n".join(
            f"@attachment:{item.name}" for item in images
        )
    return TaskProjection(worker=worker, initial_note=note, manifest=images)


def _wire(
    name: str = "image-1.png",
    digest: str = "a" * 64,
    size: int = 10,
    visibility: str = "private",
) -> dict[str, Any]:
    return {
        "name": name,
        "sha256": digest,
        "size_bytes": size,
        "mime_type": "image/png",
        "image": {"width": 8, "height": 6},
        "visibility": visibility,
    }


def _draft(
    note: str | None = None, wires: tuple[dict[str, Any], ...] = ()
) -> BeadDraft:
    return BeadDraft(
        title="T",
        description="D",
        external_ref="bob:req:abc123abc123",
        fields={"request_digest": "abc123abc123", "generation": "1"},
        initial_note=note,
        attachments=wires,
    )


def _record(note: str = "", wires: tuple[dict[str, Any], ...] = ()) -> BeadRecord:
    stored = tuple(
        StoredAttachment(
            name=str(w.get("name", "")),
            sha256=str(w.get("sha256", "")),
            size_bytes=int(w.get("size_bytes", 0)),
            visibility=str(w.get("visibility", "private")),
            mime_type=str(w.get("mime_type", "")),
        )
        for w in wires
    )
    return BeadRecord(
        id="sase-1",
        status="open",
        task_type="bob",
        external_ref="bob:req:abc123abc123",
        fields={"request_digest": "abc123abc123", "generation": "1"},
        initial_note=note,
        attachments=stored,
        initial_attachments=stored,
    )


# --------------------------------------------------------------------------- #
# Projection -> frozen manifest (no bytes move here)
# --------------------------------------------------------------------------- #


def test_text_only_projection_has_no_note_or_manifest() -> None:
    prepared = manifest_from_projection(
        _projection(0), visibility="private", uploader=MemoryUploader()
    )
    assert prepared.wires == ()
    assert prepared.draft.initial_note is None
    assert prepared.draft.attachments == ()


def test_projection_validates_the_whole_set_before_any_upload() -> None:
    uploader = MemoryUploader()
    projection = _projection(2)
    prepared = manifest_from_projection(
        projection, visibility="private", uploader=uploader
    )
    # Nothing uploaded during preparation.
    assert uploader.stored == {}
    assert uploader.uploads == 0
    assert [str(w.get("name")) for w in prepared.wires] == [
        "image-1.png",
        "image-2.png",
    ]
    assert prepared.draft.initial_note is not None
    for wire in prepared.wires:
        assert f"@attachment:{wire['name']}" in prepared.draft.initial_note


def test_repeated_bytes_reuse_one_name() -> None:
    payload = _png()
    digest = hashlib.sha256(payload).hexdigest()
    worker = MirrorRender("T")
    images = (
        ProjectedAttachment(
            name="image-1.png",
            sha256=digest,
            size=len(payload),
            kind="image",
            ext="png",
            data=payload,
            indexes=(1,),
        ),
        ProjectedAttachment(
            name="image-2.png",
            sha256=digest,
            size=len(payload),
            kind="image",
            ext="png",
            data=payload,
            indexes=(2,),
        ),
    )
    note = "Attachments mirrored from the Bob task.\n\n@attachment:image-1.png"
    projection = TaskProjection(worker=worker, initial_note=note, manifest=images)
    prepared = manifest_from_projection(
        projection, visibility="private", uploader=MemoryUploader()
    )
    assert [str(w.get("name")) for w in prepared.wires] == ["image-1.png"]


def test_prepared_mirror_keeps_audience_and_store_visibility_separate() -> None:
    prepared = manifest_from_projection(
        _projection(1),
        visibility="private",
        uploader=MemoryUploader(),
        store_visibility="public",
    )
    assert prepared.visibility == "private"
    assert prepared.store_visibility == "public"
    assert prepared.wires[0]["visibility"] == "private"


def test_unknown_captured_store_visibility_refuses() -> None:
    with pytest.raises(StoreError) as excinfo:
        manifest_from_projection(
            _projection(1),
            visibility="private",
            uploader=MemoryUploader(),
            store_visibility="unknown",
        )
    assert excinfo.value.reason == "store_unknown"


def test_projection_refuses_an_unknown_audience_before_export() -> None:
    with pytest.raises(StoreError) as excinfo:
        manifest_from_projection(
            _projection(1), visibility="unknown", uploader=MemoryUploader()
        )
    assert excinfo.value.reason == "image_refused"
    assert excinfo.value.transient is False


def test_projection_without_a_generated_note_fails_closed() -> None:
    projection = TaskProjection(
        worker=MirrorRender("T"),
        initial_note=None,
        manifest=(
            ProjectedAttachment(
                name="image-1.png",
                sha256="b" * 64,
                size=33,
                kind="image",
                ext="png",
                data=_png(),
                indexes=(1,),
            ),
        ),
    )
    with pytest.raises(StoreError) as excinfo:
        manifest_from_projection(
            projection, visibility="private", uploader=MemoryUploader()
        )
    assert excinfo.value.reason == "image_refused"


def test_projection_requires_each_generated_attachment_token() -> None:
    with pytest.raises(StoreError) as excinfo:
        manifest_from_projection(
            _projection(1, note_text="No generated image reference"),
            visibility="private",
            uploader=MemoryUploader(),
        )
    assert excinfo.value.reason == "image_refused"


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("name", "other.png", "image_refused"),
        ("sha256", "f" * 64, "manifest_mismatch"),
        ("size_bytes", "invalid", "image_refused"),
        ("size_bytes", 1, "manifest_mismatch"),
        ("visibility", "public", "image_refused"),
    ],
)
def test_projection_rejects_a_mismatched_wire_descriptor(
    field: str, value: object, reason: str
) -> None:
    projection = _projection(1)
    item = projection.manifest[0]
    valid = MemoryUploader().prepare(
        data=item.data, candidate_name=item.name, visibility="private"
    )
    bad = dict(valid, **{field: value})

    class _Uploader:
        def prepare(self, **kwargs: Any) -> dict[str, Any]:
            return bad

    with pytest.raises(StoreError) as excinfo:
        manifest_from_projection(projection, visibility="private", uploader=_Uploader())
    assert excinfo.value.reason == reason


def test_repeated_source_paths_must_produce_the_same_descriptor() -> None:
    projection = _projection(1)
    item = replace(projection.manifest[0], source_paths=("first.png", "second.png"))
    projection = replace(projection, manifest=(item,))
    base = MemoryUploader().prepare(
        data=item.data, candidate_name=item.name, visibility="private"
    )

    class _Uploader:
        def prepare(
            self, *, source_path: str | None = None, **kwargs: Any
        ) -> dict[str, Any]:
            wire = dict(base)
            if source_path == "second.png":
                wire["local_check"] = "different"
            return wire

    with pytest.raises(StoreError) as excinfo:
        manifest_from_projection(projection, visibility="private", uploader=_Uploader())
    assert excinfo.value.reason == "manifest_mismatch"


def test_projection_propagates_store_errors_and_sanitizes_other_prepare_errors() -> (
    None
):
    projection = _projection(1)

    class _StoreFailure:
        def prepare(self, **kwargs: Any) -> dict[str, Any]:
            raise StoreError("store_unavailable", "safe", transient=True)

    with pytest.raises(StoreError) as excinfo:
        manifest_from_projection(
            projection, visibility="private", uploader=_StoreFailure()
        )
    assert excinfo.value.reason == "store_unavailable"
    assert excinfo.value.transient is True

    class _InvalidImage:
        def prepare(self, **kwargs: Any) -> dict[str, Any]:
            raise ValueError("private source detail")

    with pytest.raises(StoreError) as excinfo:
        manifest_from_projection(
            projection, visibility="private", uploader=_InvalidImage()
        )
    assert excinfo.value.reason == "image_refused"
    assert "private source detail" not in str(excinfo.value)


# --------------------------------------------------------------------------- #
# Upload outside the lock, then verify before any claim
# --------------------------------------------------------------------------- #


def test_upload_skips_bytes_already_in_the_destination() -> None:
    uploader = MemoryUploader()
    prepared = manifest_from_projection(
        _projection(1), visibility="private", uploader=uploader
    )
    upload_all(prepared, uploader=uploader)
    first_uploads = uploader.uploads
    assert first_uploads == 1
    # A retry reuses the content-addressed bytes without re-uploading.
    upload_all(prepared, uploader=uploader)
    assert uploader.uploads == first_uploads


def test_transient_upload_failures_retry_on_the_same_reservation() -> None:
    uploader = MemoryUploader()
    uploader.fail_uploads = 1
    prepared = manifest_from_projection(
        _projection(1), visibility="private", uploader=MemoryUploader()
    )
    with pytest.raises(StoreError) as excinfo:
        upload_all(prepared, uploader=uploader)
    assert excinfo.value.transient is True
    assert excinfo.value.reason == "upload_incomplete"
    # The same frozen draft succeeds on retry.
    upload_all(prepared, uploader=uploader)


def test_missing_bytes_after_upload_never_claim_an_incomplete_mirror() -> None:
    uploader = MemoryUploader()
    uploader.fail_verify = True
    prepared = manifest_from_projection(
        _projection(1), visibility="private", uploader=MemoryUploader()
    )
    with pytest.raises(StoreError) as excinfo:
        upload_all(prepared, uploader=uploader)
    assert excinfo.value.reason == "unpublished_bytes"
    assert excinfo.value.transient is False


@pytest.mark.parametrize(
    ("verify_first", "upload_error", "verify_after", "reason"),
    [
        (RuntimeError("probe"), None, True, "store_unavailable"),
        (False, RuntimeError("write"), True, "upload_incomplete"),
        (False, None, RuntimeError("confirm"), "store_unavailable"),
        (
            StoreError("store_unavailable", "safe", transient=True),
            None,
            True,
            "store_unavailable",
        ),
        (
            False,
            StoreError("upload_incomplete", "safe", transient=True),
            True,
            "upload_incomplete",
        ),
    ],
)
def test_upload_adapter_failures_keep_their_safe_retry_classification(
    verify_first: object,
    upload_error: Exception | None,
    verify_after: object,
    reason: str,
) -> None:
    prepared = manifest_from_projection(
        _projection(1), visibility="private", uploader=MemoryUploader()
    )

    class _Uploader:
        verify_calls = 0

        def verify(self, wire: Any) -> bool:
            self.verify_calls += 1
            behavior = verify_first if self.verify_calls == 1 else verify_after
            if isinstance(behavior, Exception):
                raise behavior
            return bool(behavior)

        def upload(self, wire: Any) -> None:
            if upload_error is not None:
                raise upload_error

    with pytest.raises(StoreError) as excinfo:
        upload_all(prepared, uploader=_Uploader())
    assert excinfo.value.reason == reason
    assert excinfo.value.transient is True


# --------------------------------------------------------------------------- #
# Recovery: the frozen draft, the stored bead, and the destination bytes
# --------------------------------------------------------------------------- #


def test_recovered_manifest_matches_by_name_digest_size_and_audience() -> None:
    wire = _wire()
    draft = _draft("Images mirrored.\n\n@attachment:image-1.png\n", (wire,))
    assert recovered_draft_matches(draft, _record(draft.initial_note or "", (wire,)))
    assert draft_manifest_matches(draft, _record(draft.initial_note or "", (wire,)))


def test_changed_bytes_under_the_same_path_never_count_as_recovery() -> None:
    wire = _wire(digest="a" * 64, size=10)
    changed = _wire(digest="b" * 64, size=10)
    draft = _draft("n @attachment:image-1.png\n", (wire,))
    assert not recovered_draft_matches(
        draft, _record("n @attachment:image-1.png\n", (changed,))
    )


def test_changed_size_or_audience_holds_without_rewriting() -> None:
    wire = _wire(size=10, visibility="private")
    draft = _draft("n @attachment:image-1.png\n", (wire,))
    assert not recovered_draft_matches(
        draft, _record("n @attachment:image-1.png\n", (_wire(size=11),))
    )
    assert not recovered_draft_matches(
        draft, _record("n @attachment:image-1.png\n", (_wire(visibility="public"),))
    )


def test_verify_recovered_needs_every_byte_in_the_destination() -> None:
    wire = _wire(digest="c" * 64, size=12)
    record = _record("n @attachment:image-1.png\n", (wire,))
    uploader = MemoryUploader()
    assert verify_recovered(record, uploader=uploader) is False
    uploader.stored["c" * 64] = b"bytes"
    assert verify_recovered(record, uploader=uploader) is True


def test_recovery_refuses_a_missing_mime_type_without_guessing_png() -> None:
    wire = _wire()
    note = "n @attachment:image-1.png"
    record = _record(note, (dict(wire, mime_type=""),))
    uploader = MemoryUploader(stored={wire["sha256"]: b"bytes"})
    assert not recovered_draft_matches(_draft(note, (wire,)), record)
    assert not verify_recovered(record, uploader=uploader)


def test_recovery_checks_initial_mirror_and_ignores_unrelated_later_files() -> None:
    wire = _wire()
    note = "n @attachment:image-1.png"
    draft = _draft(note, (wire,))
    initial = _record(note, (wire,)).attachments
    other = _wire(name="later.png", digest="b" * 64)
    record = replace(_record(note, (wire, other)), initial_attachments=initial)
    uploader = MemoryUploader(stored={wire["sha256"]: b"bytes"})
    assert recovered_draft_matches(draft, record)
    assert verify_recovered(record, uploader=uploader)
    changed = _record(note, (dict(wire, sha256="c" * 64),)).attachments
    assert not recovered_draft_matches(draft, replace(record, attachments=changed))
    assert not recovered_draft_matches(
        draft, replace(record, initial_attachments=changed)
    )


def test_later_upload_cannot_replace_a_missing_initial_attachment() -> None:
    wire = _wire()
    note = "n @attachment:image-1.png"
    record = replace(_record(note, (wire,)), initial_attachments=())
    uploader = MemoryUploader(stored={wire["sha256"]: b"bytes"})
    assert not recovered_draft_matches(_draft(note, (wire,)), record)
    assert not verify_recovered(record, uploader=uploader)


def test_verify_recovered_treats_reader_errors_as_missing_bytes() -> None:
    record = _record("n @attachment:image-1.png", (_wire(),))
    seen = []

    class _Uploader:
        def verify(self, wire: Any) -> bool:
            seen.append(wire["mime_type"])
            raise RuntimeError("remote reader failed")

    assert verify_recovered(record, uploader=_Uploader()) is False
    assert seen == ["image/png"]


def test_empty_manifest_matches_only_an_empty_roster() -> None:
    assert recovered_draft_matches(_draft(), _record())
    assert not recovered_draft_matches(_draft(), _record("", (_wire(),)))
    assert not recovered_draft_matches(
        _draft("note @attachment:image-1.png\n", (_wire(),)), _record()
    )


# --------------------------------------------------------------------------- #
# Preflight, directory, and owner authorization
# --------------------------------------------------------------------------- #


class _Beads:
    def __init__(self, matches: tuple[BeadRecord, ...] = ()) -> None:
        self.matches = matches
        self.lookups = 0

    def draft(self, project: str, external_ref: str, draft: Any) -> Any:
        assert draft is None, "preflight is lookup-only"
        self.lookups += 1
        return SimpleNamespace(matches=self.matches)


def test_preflight_lookup_never_writes() -> None:
    beads = _Beads()
    assert preflight_lookup(beads, "sase", "bob:req:x") == ()
    assert beads.lookups == 1


@pytest.mark.parametrize("failure", [SaseApiError("draft"), RuntimeError("detail")])
def test_preflight_lookup_preserves_sase_errors_and_sanitizes_other_errors(
    failure: Exception,
) -> None:
    class _FailingBeads:
        def draft(self, *args: Any) -> Any:
            raise failure

    with pytest.raises((SaseApiError, StoreError)) as excinfo:
        preflight_lookup(_FailingBeads(), "project", "ref")
    if isinstance(failure, SaseApiError):
        assert excinfo.value is failure
    else:
        assert isinstance(excinfo.value, StoreError)
        assert excinfo.value.reason == "store_unavailable"
        assert "detail" not in str(excinfo.value)


def test_beads_store_fresh_falls_back_without_inferring_a_sidecar() -> None:
    private = StoreVisibility("beads", "private", "metadata")

    class _Directory:
        def visibility(self, project: Any, mode: str = "direct") -> StoreVisibility:
            return private

    assert beads_store_fresh(_Directory(), object()) is private


def test_beads_store_prefers_a_fresh_per_store_answer() -> None:
    fresh_answer = StoreVisibility("beads", "public", "gh")
    stale = StoreVisibility("beads", "private", "cache")

    class _Directory(SaseDirectory):
        def __init__(self) -> None:
            pass

    directory = _Directory()
    calls: list[bool] = []

    class _Resolver:
        def for_store(self, project: Any, store: str, *, fresh: bool = False) -> Any:
            calls.append(fresh)
            assert store == "beads"
            return fresh_answer

    directory._visibility = _Resolver()  # type: ignore[attr-defined]
    assert beads_store_fresh(directory, object()) is fresh_answer
    assert calls == [True]
    # The mode-wide answer stays cached independently.
    _ = stale


def test_owner_authorization_uses_allow_public() -> None:
    config = SimpleNamespace(allow_public=True, issues=())

    class _Project:
        key = "sase"
        name = "SASE"

    assert owner_authorizes_public(config, _Project()) is True
    assert (
        owner_authorizes_public(SimpleNamespace(allow_public=False), _Project())
        is False
    )
    assert (
        owner_authorizes_public(
            SimpleNamespace(
                allow_public=True, issues=("bob_sase.private_sources: bad",)
            ),
            _Project(),
        )
        is False
    )
    assert owner_authorizes_public(SimpleNamespace(), _Project()) is False


def test_host_uploader_requires_owner_authorization_for_public_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.config
    from sase.bead.attachments.task_import import TaskAttachmentSourceProvenance

    monkeypatch.setattr(sase.config, "get_machine_name", lambda: "athena")
    project = SimpleNamespace(key="gh_o__sase", name="Sase Lab")
    private = host_uploader_for(project, SimpleNamespace(allow_public=False), "private")
    assert isinstance(private, HostUploader)
    assert isinstance(private.provenance, TaskAttachmentSourceProvenance)
    assert private.provenance.owner_authorized is True
    assert private.provenance.writer == "athena"
    assert private.provenance.destination == "private"

    public = host_uploader_for(project, SimpleNamespace(allow_public=True), "public")
    assert public.provenance.owner_authorized is True
    assert public.provenance.destination == "public"

    with pytest.raises(StoreError) as excinfo:
        host_uploader_for(project, SimpleNamespace(allow_public=False), "public")
    assert excinfo.value.reason == "image_refused"
    with pytest.raises(StoreError) as excinfo:
        host_uploader_for(project, SimpleNamespace(allow_public=False), "unknown")
    assert excinfo.value.reason == "store_unknown"


def test_host_uploader_prepares_uploads_and_confirms_the_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sase.bead.attachments.task_import import TaskAttachmentSourceProvenance

    from bob_sase import sase_api

    calls: dict[str, Any] = {}
    target_store = object()
    wire = _wire(size=7)
    imported = SimpleNamespace(
        visibility="private",
        wire=wire,
        stores={"git": target_store},
        tier_name="git",
        sha256=wire["sha256"],
        mime_type="image/png",
    )

    def prepare(
        context: Any, provenance: Any, stream: Any, *, expected_kind: str
    ) -> Any:
        calls["kind"] = expected_kind
        calls["context"] = context
        calls["provenance"] = provenance
        calls["bytes"] = stream.read()
        return imported

    def upload(prepared: Any) -> None:
        calls["uploaded"] = prepared is imported

    def confirm(prepared: Any) -> None:
        calls["confirmed"] = prepared

    monkeypatch.setattr(sase_api, "prepare_task_attachment_import", prepare)
    monkeypatch.setattr(sase_api, "upload_prepared_task_attachment", upload)
    monkeypatch.setattr(sase_api, "confirm_prepared_task_attachment", confirm)
    provenance = TaskAttachmentSourceProvenance(
        caller="host", writer="athena", owner_authorized=True
    )
    uploader = HostUploader("destination", provenance)
    made = uploader.prepare(
        data=b"private-fixture",
        candidate_name="image-1.png",
        visibility="private",
        source_path="local/source.png",
    )
    assert made == wire
    assert calls["kind"] == "image"
    assert calls["provenance"].writer == "athena"
    assert calls["provenance"].destination == "private"
    assert calls["context"] == "destination"
    assert calls["bytes"] == b"private-fixture"
    assert calls["provenance"].source_path == "local/source.png"
    assert calls["provenance"].candidate_name == "image-1.png"
    uploader.upload(made)
    assert calls["uploaded"] is True
    assert uploader.verify(made) is True
    assert calls["confirmed"] is imported


def _task_image_exc(name: str, message: str, **kwargs: Any) -> BaseException:
    import sase.bead.attachments.task_import as task_import

    return getattr(task_import, name)(message, **kwargs)


@pytest.mark.parametrize(
    ("factory", "reason", "transient"),
    [
        (
            lambda: _task_image_exc(
                "TaskImageValidationError", "empty stream at /vault/secret.png"
            ),
            "image_refused",
            False,
        ),
        (
            lambda: _task_image_exc(
                "TaskImagePolicyError",
                "refused /vault/secret.png",
                outcome="refuse",
            ),
            "image_refused",
            False,
        ),
        (
            lambda: _task_image_exc(
                "TaskImageStoreError",
                "attachments role disabled for /vault/secret.png",
            ),
            "image_refused",
            False,
        ),
        (
            lambda: _task_image_exc(
                "TaskImageStoreError",
                "destination public attachments store remote visibility "
                "could not be verified as public",
            ),
            "store_unknown",
            False,
        ),
        (
            lambda: RuntimeError("disk path /vault/secret.png"),
            "store_unavailable",
            True,
        ),
    ],
)
def test_host_uploader_maps_preparation_errors_without_exposing_details(
    monkeypatch: pytest.MonkeyPatch,
    factory: Any,
    reason: str,
    transient: bool,
) -> None:
    from sase.bead.attachments.task_import import TaskAttachmentSourceProvenance

    from bob_sase import sase_api

    def fail(*args: Any, expected_kind: str) -> Any:
        assert expected_kind == "image"
        raise factory()

    monkeypatch.setattr(sase_api, "prepare_task_attachment_import", fail)
    uploader = HostUploader(
        "destination", TaskAttachmentSourceProvenance(caller="host", writer="athena")
    )
    with pytest.raises(StoreError) as excinfo:
        uploader.prepare(
            data=b"private", candidate_name="image-1.png", visibility="private"
        )
    assert excinfo.value.reason == reason
    assert excinfo.value.transient is transient
    assert "secret.png" not in str(excinfo.value)
    assert "/vault" not in str(excinfo.value)


def test_host_uploader_refuses_unprepared_or_failed_uploads_and_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sase.bead.attachments.task_import import TaskAttachmentSourceProvenance

    from bob_sase import sase_api

    uploader = HostUploader(
        "destination", TaskAttachmentSourceProvenance(caller="host", writer="athena")
    )
    wire = _wire()
    with pytest.raises(StoreError) as excinfo:
        uploader.upload(wire)
    assert excinfo.value.reason == "image_refused"
    assert uploader.verify(wire) is False

    imported = SimpleNamespace(
        visibility="private",
        wire=wire,
        stores={"git": object()},
        tier_name="git",
        sha256=wire["sha256"],
        mime_type="image/png",
    )
    monkeypatch.setattr(
        sase_api,
        "prepare_task_attachment_import",
        lambda *args, expected_kind: imported,
    )
    uploader.prepare(
        data=b"private",
        candidate_name="image-1.png",
        visibility="private",
    )

    def fail_upload(prepared: Any) -> None:
        raise RuntimeError("remote write detail")

    monkeypatch.setattr(sase_api, "upload_prepared_task_attachment", fail_upload)
    with pytest.raises(StoreError) as excinfo:
        uploader.upload(wire)
    assert excinfo.value.reason == "upload_incomplete"
    assert excinfo.value.transient is True

    def fail_confirm(prepared: Any) -> None:
        raise RuntimeError("private store detail")

    monkeypatch.setattr(sase_api, "confirm_prepared_task_attachment", fail_confirm)
    assert uploader.verify(wire) is False


@pytest.mark.parametrize("visibility", ["private", "public"])
def test_agent_uploader_uses_store_audience_and_never_calls_host_import(
    monkeypatch: pytest.MonkeyPatch, visibility: str
) -> None:
    from bob_sase import sase_api

    def fail_host(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("agent uploader must not call host import")

    monkeypatch.setattr(sase_api, "prepare_task_attachment_import", fail_host)
    monkeypatch.setattr(sase_api, "machine_name", lambda: "athena")
    uploader = agent_uploader_for(
        SimpleNamespace(key="destination"),
        visibility,
        SimpleNamespace(allow_public=True),
    )
    wire = _wire(visibility=visibility)
    imported = SimpleNamespace(visibility=visibility, wire=wire)

    def prepare(
        context: Any, provenance: Any, stream: Any, *, expected_kind: str
    ) -> Any:
        assert expected_kind == "image"
        assert context == "destination"
        assert stream.read() == b"fixture"
        assert provenance.caller == "agent"
        assert provenance.writer == "athena"
        assert provenance.owner_authorized is True
        assert provenance.destination == visibility
        assert provenance.source_path == "local/source.png"
        return imported

    monkeypatch.setattr(sase_api, "prepare_agent_task_attachment_import", prepare)
    monkeypatch.setattr(
        sase_api, "upload_prepared_task_attachment", lambda prepared: None
    )
    monkeypatch.setattr(
        sase_api, "confirm_prepared_task_attachment", lambda prepared: None
    )
    made = uploader.prepare(
        data=b"fixture",
        candidate_name="image-1.png",
        visibility=visibility,
        source_path="local/source.png",
    )
    assert made == wire
    uploader.upload(made)
    assert uploader.verify(made) is True


def test_agent_uploader_rejects_mismatched_import_and_wire_visibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bob_sase import sase_api

    monkeypatch.setattr(sase_api, "machine_name", lambda: "athena")
    uploader = agent_uploader_for(SimpleNamespace(key="destination"), "private", None)
    wire = _wire()
    public_prepared = SimpleNamespace(
        visibility="public",
        wire=_wire(visibility="public"),
        stores={"git": object()},
        tier_name="git",
        sha256=wire["sha256"],
        mime_type="image/png",
    )
    monkeypatch.setattr(
        sase_api,
        "prepare_agent_task_attachment_import",
        lambda *_a, **_k: public_prepared,
    )
    with pytest.raises(StoreError) as excinfo:
        uploader.prepare(
            data=b"private-fixture",
            candidate_name="image-1.png",
            visibility="private",
        )
    assert excinfo.value.reason == "image_refused"

    mixed = SimpleNamespace(
        visibility="private",
        wire=_wire(visibility="public"),
        stores={"git": object()},
        tier_name="git",
        sha256=wire["sha256"],
        mime_type="image/png",
    )
    monkeypatch.setattr(
        sase_api, "prepare_agent_task_attachment_import", lambda *_a, **_k: mixed
    )
    with pytest.raises(StoreError) as excinfo:
        uploader.prepare(
            data=b"private-fixture",
            candidate_name="image-1.png",
            visibility="private",
        )
    assert excinfo.value.reason == "image_refused"


@pytest.mark.parametrize("writer", ["", "  "])
def test_uploaders_refuse_missing_writer_before_import(
    monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    from bob_sase import sase_api

    monkeypatch.setattr(sase_api, "machine_name", lambda: writer)
    project = SimpleNamespace(key="destination")
    config = SimpleNamespace(allow_public=True)
    with pytest.raises(StoreError, match="sase config init") as host:
        host_uploader_for(project, config, "public")
    with pytest.raises(StoreError, match="sase config init") as agent:
        agent_uploader_for(project, "private", config)
    assert host.value.reason == agent.value.reason == "image_refused"


def test_agent_uploader_for_builds_private_agent_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.config
    from sase.bead.attachments.task_import import TaskAttachmentSourceProvenance

    monkeypatch.setattr(sase.config, "get_machine_name", lambda: "athena")
    project = SimpleNamespace(key="gh_o__sase", name="Sase Lab")
    uploader = agent_uploader_for(
        project, "private", SimpleNamespace(allow_public=False)
    )
    assert isinstance(uploader, AgentUploader)
    assert isinstance(uploader.provenance, TaskAttachmentSourceProvenance)
    assert uploader.provenance.caller == "agent"
    assert uploader.provenance.destination == "private"
    assert uploader.provenance.owner_authorized is True
    import pytest as _pytest

    with _pytest.raises(StoreError):
        agent_uploader_for(project, "public", SimpleNamespace(allow_public=False))
    assert uploader.provenance.writer == "athena"
    assert uploader.destination_context == "gh_o__sase"


@pytest.mark.parametrize(
    ("factory", "reason", "transient"),
    [
        (
            lambda: _task_image_exc(
                "TaskImageValidationError", "empty stream at /vault/secret.png"
            ),
            "image_refused",
            False,
        ),
        (
            lambda: _task_image_exc(
                "TaskImagePolicyError",
                "refused /vault/secret.png",
                outcome="refuse",
            ),
            "image_refused",
            False,
        ),
        (
            lambda: _task_image_exc(
                "TaskImageStoreError",
                "attachments role disabled for /vault/secret.png",
            ),
            "image_refused",
            False,
        ),
        (
            lambda: _task_image_exc(
                "TaskImageStoreError",
                "destination public attachments store remote visibility "
                "could not be verified as public",
            ),
            "store_unknown",
            False,
        ),
        (
            lambda: RuntimeError("disk path /vault/secret.png"),
            "store_unavailable",
            True,
        ),
    ],
)
def test_agent_uploader_maps_preparation_errors_without_exposing_details(
    monkeypatch: pytest.MonkeyPatch,
    factory: Any,
    reason: str,
    transient: bool,
) -> None:
    from sase.bead.attachments.task_import import TaskAttachmentSourceProvenance

    from bob_sase import sase_api

    def fail(*args: Any, expected_kind: str) -> Any:
        assert expected_kind == "image"
        raise factory()

    monkeypatch.setattr(sase_api, "prepare_agent_task_attachment_import", fail)
    uploader = AgentUploader(
        "destination",
        TaskAttachmentSourceProvenance(
            caller="agent", writer="athena", destination="private"
        ),
    )
    with pytest.raises(StoreError) as excinfo:
        uploader.prepare(
            data=b"private", candidate_name="image-1.png", visibility="private"
        )
    assert excinfo.value.reason == reason
    assert excinfo.value.transient is transient
    assert "secret.png" not in str(excinfo.value)
    assert "/vault" not in str(excinfo.value)


def test_store_module_has_no_sase_imports() -> None:
    import bob_sase.store as store_mod

    source = Path(store_mod.__file__).read_text(encoding="utf-8")
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        assert not stripped.startswith("from sase")
        assert not stripped.startswith("import sase")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _private_image_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """A private-only destination project for HostUploader contract tests."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in (
        "SASE_AGENT",
        "SASE_AGENT_NAME",
        "SASE_MONITOR_ID",
        "SASE_ARTIFACTS_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "sase-bob tests")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "tests@example.invalid")

    from sase.bead.cross_project import BeadStoreOrigin
    from sase.bead.project import BeadProject
    from sase.core.paths import sase_projects_dir
    from sase.sdd._sidecar_bare import ensure_attachments_private_bare_clone

    project_name = "jpegdest"
    sandbox = Path(os.environ["SASE_PYTEST_SANDBOX_DIR"])
    project_root = Path(tempfile.mkdtemp(prefix="jpegdest-", dir=sandbox))
    _git(project_root, "init", "-b", "main")
    _git(project_root, "config", "user.name", "Tests")
    _git(project_root, "config", "user.email", "tests@example.test")
    remotes = tmp_path / "remotes"
    remotes.mkdir()
    private_remote = remotes / f"{project_name}-attachments-private.git"
    _git(remotes, "init", "--bare", "-b", "main", private_remote.name)
    _git(private_remote, "config", "uploadpack.allowFilter", "true")
    _git(private_remote, "config", "uploadpack.allowAnySHA1InWant", "true")
    plans_remote = remotes / f"{project_name}-plans.git"
    _git(remotes, "init", "--bare", "-b", "main", plans_remote.name)
    beads_remote = remotes / f"{project_name}-beads.git"
    _git(remotes, "init", "--bare", "-b", "main", beads_remote.name)
    (project_root / "sase").mkdir()
    (project_root / "sase" / "sase.yml").write_text(
        "\n".join(
            [
                "vcs_provider: bare_git",
                "repos:",
                "  sidecar:",
                "    builtin:",
                "      plans:",
                f"        remote_url: file://{plans_remote}",
                "      beads:",
                f"        remote_url: file://{beads_remote}",
                "    custom:",
                "      attachments-private:",
                f"        remote_url: file://{private_remote}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    beads_proj = BeadProject.init(project_root, beads_dirname="sase/repos/beads")
    proj_dir = sase_projects_dir() / project_name
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / f"{project_name}.sase").write_text(
        f"WORKSPACE_DIR: {project_root}/\n", encoding="utf-8"
    )
    priv_clone = proj_dir / "repos" / "attachments-private"
    ensure_attachments_private_bare_clone(priv_clone, f"file://{private_remote}")
    (project_root / ".sase").mkdir(exist_ok=True)
    (project_root / ".sase" / "sdd-store.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "storage": "sidecar_repos",
                "sidecars": {
                    "plans": {
                        "repo": f"{project_name}-plans",
                        "remote_url": f"file://{plans_remote}",
                    },
                    "beads": {
                        "repo": f"{project_name}-beads",
                        "remote_url": f"file://{beads_remote}",
                    },
                    "attachments-private": {
                        "repo": f"{project_name}-attachments-private",
                        "remote_url": f"file://{private_remote}",
                    },
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    origin = BeadStoreOrigin(
        project_key=project_name,
        project_label=project_name,
        primary_workspace=project_root,
        beads_dir=beads_proj.beads_dir,
    )
    return {"origin": origin, "private_remote": private_remote}


def test_host_uploader_round_trips_jpeg_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from io import BytesIO

    from PIL import Image
    from sase.bead.attachments.task_import import TaskAttachmentSourceProvenance

    from bob_sase.sase_api import task_attachment_source_provenance

    setup = _private_image_destination(tmp_path, monkeypatch)
    buf = BytesIO()
    Image.new("RGB", (4, 3), color=(200, 30, 30)).save(buf, format="JPEG")
    jpeg = buf.getvalue()
    provenance = task_attachment_source_provenance(
        caller="host",
        writer="athena",
        owner_authorized=True,
        destination="private",
    )
    assert isinstance(provenance, TaskAttachmentSourceProvenance)
    uploader = HostUploader(setup["origin"], provenance)
    wire = uploader.prepare(
        data=jpeg,
        candidate_name="image-1.jpg",
        visibility="private",
    )
    assert wire["name"] == "image-1.jpg"
    assert wire["mime_type"] == "image/jpeg"
    uploader.upload(wire)
    assert uploader.verify(wire) is True


def _git_ls_tree(remote: Path, branch: str = "main") -> list[str]:
    result = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", branch],
        cwd=remote,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def test_agent_prepare_task_mirror_round_trips_png_under_agent_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from io import BytesIO

    from PIL import Image

    from bob_sase.config import parse_config
    from bob_sase.draft import prepare_task_mirror
    from bob_sase.linked_tasks import LinkedTaskFinder
    from bob_sase.sase_client import SaseProject
    from fakes.fake_vault import FakeVault, tagged

    setup = _private_image_destination(tmp_path, monkeypatch)
    monkeypatch.setenv("SASE_AGENT_NAME", "worker")
    monkeypatch.setattr("sase.config.get_machine_name", lambda: "athena")
    buf = BytesIO()
    Image.new("RGB", (4, 3), color=(20, 120, 220)).save(buf, format="PNG")
    png = buf.getvalue()
    vault = FakeVault(project="jpegdest")
    vault.image_bytes = png
    vault.add("sase.md", tagged("Shot", block_id="img1", images=["img/shot.png"]))
    line = vault.request_for_task("sase.md#^img1")
    project = SaseProject(key="jpegdest", name="jpegdest", aliases=())

    class _Directory:
        def projects(self) -> list[SaseProject]:
            return [project]

        def visibility(self, _project: SaseProject) -> StoreVisibility:
            return StoreVisibility("jpegdest-beads", "private", "gh")

    config = parse_config({}, source="test")
    finder = LinkedTaskFinder(bob=vault, directory=_Directory(), config=config)
    _projection, prepared, uploader = prepare_task_mirror(
        bob=vault,
        destination_key="jpegdest",
        line=line,
        directory=_Directory(),
        config=config,
        finder=finder,
        caller="agent",
    )
    assert isinstance(uploader, AgentUploader)
    assert prepared.visibility == "private"
    assert prepared.store_visibility == "private"
    assert prepared.wires[0]["visibility"] == "private"
    upload_all(prepared, uploader=uploader)
    sha = str(prepared.wires[0]["sha256"])
    private_files = _git_ls_tree(setup["private_remote"])
    object_path = f"files/objects/sha256/{sha[:2]}/{sha}"
    assert object_path in private_files or f"{object_path}.png" in private_files

    # The generalized entrypoint downgrades an ambient host to the agent
    # policy too. A private import succeeds and cannot widen its audience.
    _, marked, host = prepare_task_mirror(
        bob=vault,
        destination_key="jpegdest",
        line=line,
        directory=_Directory(),
        config=config,
        finder=finder,
        caller="host",
    )
    assert isinstance(host, HostUploader)
    assert marked.wires == prepared.wires
    assert host.verify(marked.wires[0])
    with pytest.raises(StoreError) as excinfo:
        host.prepare(data=png, candidate_name="image-1.png", visibility="public")
    assert excinfo.value.reason == "image_refused"


# --------------------------------------------------------------------------- #
# Draft validation before any side effect
# --------------------------------------------------------------------------- #


def test_draft_with_attachments_needs_note_text_and_tokens() -> None:
    from bob_sase.sase_api import _draft_attachment_problems

    wire = _wire()
    assert _draft_attachment_problems(_draft()) == []
    problems = _draft_attachment_problems(_draft(None, (wire,)))
    assert any(name == "initial_note" for name, _ in problems)
    problems = _draft_attachment_problems(_draft("unrelated note\n", (wire,)))
    assert any(name == "initial_note" for name, _ in problems)
    problems = _draft_attachment_problems(
        _draft("note @attachment:image-1.png\n", (_wire(visibility="unknown"),))
    )
    assert any(name == "attachments" for name, _ in problems)


def test_draft_bead_refuses_an_invalid_manifest_before_opening_a_store() -> None:
    from bob_sase.sase_api import draft_bead

    def _must_not_open(project: str) -> Any:
        raise AssertionError("validation must precede any side effect")

    with pytest.raises(FieldProblemError):
        draft_bead(
            "sase",
            "bob:req:abc123abc123",
            _draft(None, (_wire(),)),
            open_store=_must_not_open,  # type: ignore[arg-type]
        )
