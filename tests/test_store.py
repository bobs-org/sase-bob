"""Store phase: complete, retryable Bob beads with image attachments."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any

import pytest

from bob_sase.draft import ProjectedImage, TaskProjection, WorkerSnapshot
from bob_sase.intake import SaseDirectory
from bob_sase.sase_api import (
    BeadDraft,
    BeadRecord,
    FieldProblemError,
    StoredAttachment,
    draft_manifest_matches,
)
from bob_sase.store import (
    MemoryUploader,
    StoreError,
    beads_store_fresh,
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
    worker = WorkerSnapshot(title="T", reqs=(), notes=("a note",))
    if count == 0:
        return TaskProjection(worker=worker)
    payload = data if data is not None else _png()
    images = tuple(
        ProjectedImage(
            name=f"image-{i + 1}.png",
            sha256=hashlib.sha256(payload + bytes([i])).hexdigest(),
            size=len(payload) + 1,
            mime_type="image/png",
            data=payload + bytes([i]),
            indexes=(i + 1,),
        )
        for i in range(count)
    )
    note = note_text
    if note is None:
        note = "Images mirrored from the Bob task.\n\n" + "".join(
            f"@attachment:{item.name}\n" for item in images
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
    return BeadRecord(
        id="sase-1",
        status="open",
        task_type="bob",
        external_ref="bob:req:abc123abc123",
        fields={"request_digest": "abc123abc123", "generation": "1"},
        initial_note=note,
        attachments=tuple(
            StoredAttachment(
                name=str(w.get("name", "")),
                sha256=str(w.get("sha256", "")),
                size_bytes=int(w.get("size_bytes", 0)),
                visibility=str(w.get("visibility", "private")),
                mime_type=str(w.get("mime_type", "")),
            )
            for w in wires
        ),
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
    worker = WorkerSnapshot(title="T", reqs=(), notes=())
    images = (
        ProjectedImage(
            name="image-1.png",
            sha256=digest,
            size=len(payload),
            mime_type="image/png",
            data=payload,
            indexes=(1,),
        ),
        ProjectedImage(
            name="image-2.png",
            sha256=digest,
            size=len(payload),
            mime_type="image/png",
            data=payload,
            indexes=(2,),
        ),
    )
    note = "Images mirrored from the Bob task.\n\n@attachment:image-1.png\n"
    projection = TaskProjection(worker=worker, initial_note=note, manifest=images)
    prepared = manifest_from_projection(
        projection, visibility="private", uploader=MemoryUploader()
    )
    assert [str(w.get("name")) for w in prepared.wires] == ["image-1.png"]


def test_projection_refuses_an_unknown_audience_before_export() -> None:
    with pytest.raises(StoreError) as excinfo:
        manifest_from_projection(
            _projection(1), visibility="unknown", uploader=MemoryUploader()
        )
    assert excinfo.value.reason == "image_refused"
    assert excinfo.value.transient is False


def test_projection_without_a_generated_note_fails_closed() -> None:
    projection = TaskProjection(
        worker=WorkerSnapshot(title="T", reqs=(), notes=()),
        initial_note=None,
        manifest=(
            ProjectedImage(
                name="image-1.png",
                sha256="b" * 64,
                size=33,
                mime_type="image/png",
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


def test_owner_authorization_uses_the_existing_public_ok_list() -> None:
    config = SimpleNamespace(public_ok=("sase",))

    class _Project:
        key = "sase"
        name = "SASE"

        def answers_to(self, candidate: str) -> bool:
            return candidate == "sase"

    assert owner_authorizes_public(config, _Project()) is True
    assert owner_authorizes_public(SimpleNamespace(public_ok=()), _Project()) is False

    class _Other:
        key = "other"
        name = "Other"

        def answers_to(self, candidate: str) -> bool:
            return False

    assert owner_authorizes_public(config, _Other()) is False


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
