"""Real-binary proofs for the mirror-tooling phase: digest, CLI, and edges."""

from __future__ import annotations

import hashlib
import json
import os
import struct
from pathlib import Path
from typing import Any

FLICKER_MARKER = "mirror-flicker-proof"
LABELS_MARKER = "mirror-labels-proof"
SECRET_MARKER = "mirror-secret-proof"
OVERCAP_MARKER = "mirror-overcap-proof"
CLAIM_MARKER = "mirror-claim-proof"

SECRET_ENV_VAR = "E2E_MIRROR_SECRET"
SECRET_FALLBACK = "e2e-mirror-secret-7f3a9c"

_VIDEO_PAYLOAD = bytes(range(256)) * 4


def _mp4_bytes(payload: bytes = _VIDEO_PAYLOAD) -> bytes:
    ftyp = struct.pack(">I4s", 20, b"ftyp") + b"isom" + struct.pack(">I", 0) + b"isom"
    return ftyp + struct.pack(">I4s", 8 + len(payload), b"mdat") + payload


def _m4a_bytes(payload: bytes = _VIDEO_PAYLOAD) -> bytes:
    ftyp = struct.pack(">I4s", 20, b"ftyp") + b"M4A " + struct.pack(">I", 0) + b"M4A "
    return ftyp + struct.pack(">I4s", 8 + len(payload), b"mdat") + payload


def _pdf_bytes() -> bytes:
    return b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"


def _svg_bytes() -> bytes:
    return b'<svg xmlns="http://www.w3.org/2000/svg"><text>mirror</text></svg>'


def _heic_bytes() -> bytes:
    return struct.pack(">I4s", 24, b"ftyp") + b"heic" + b"\x00" * 12


def _mirror_secret() -> str:
    return os.environ.get(SECRET_ENV_VAR, SECRET_FALLBACK)


def _seed_vault(mixed: Any) -> dict[str, Any]:
    from e2e.real_sase_privacy import _write_area_note
    from e2e.real_sase_sandbox import SASE_DISPLAY

    vault = mixed.vault
    vid = vault / "vid"
    vid.mkdir(parents=True, exist_ok=True)
    img = vault / "img"
    img.mkdir(parents=True, exist_ok=True)
    clips = vault / "file"
    clips.mkdir(parents=True, exist_ok=True)

    flicker = _mp4_bytes()
    (vid / "mirror-flicker.mp4").write_bytes(flicker)
    flicker_note = _write_area_note(
        mixed,
        relative="areas/mirror-flicker.md",
        project_name=SASE_DISPLAY,
        body=(
            "# Mirror flicker\n\n"
            f"- [ ] #task mirror the flicker video {FLICKER_MARKER} #agent\n"
            "  - ![[vid/mirror-flicker.mp4|400]]\n"
        ),
    )

    title_png = bytes([137, 80, 78, 71, 13, 10, 26, 10]) + b"\x00" * 64
    req_mp4 = _mp4_bytes(b"req" * 300)
    check_jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"
    heic = _heic_bytes()
    svg = _svg_bytes()
    audio = _m4a_bytes(b"audio" * 300)
    pdf = _pdf_bytes()
    (img / "mirror-title.png").write_bytes(title_png)
    (img / "mirror-check.jpg").write_bytes(check_jpg)
    (vid / "mirror-req.mp4").write_bytes(req_mp4)
    (img / "mirror-brand.heic").write_bytes(heic)
    (img / "mirror-vector.svg").write_bytes(svg)
    (vid / "mirror-note.m4a").write_bytes(audio)
    (clips / "mirror-doc.pdf").write_bytes(pdf)
    labels_note = _write_area_note(
        mixed,
        relative="areas/mirror-labels.md",
        project_name=SASE_DISPLAY,
        body=(
            "# Mirror labels\n\n"
            "- [ ] #task title labels ![[img/mirror-title.png]] "
            f"{LABELS_MARKER} #agent\n"
            "  - [ ] req labels ![[vid/mirror-req.mp4]]\n"
            "  - [ ] check labels ![[img/mirror-check.jpg]]\n"
            "  - ![[img/mirror-brand.heic]]\n"
            "  - ![[img/mirror-vector.svg]]\n"
            "  - ![[vid/mirror-note.m4a]]\n"
            "  - ![[file/mirror-doc.pdf]]\n"
        ),
    )

    secret = _mirror_secret()
    (clips / "clip-mirror-secret.md").write_text(
        f"clip carries {secret}\n", encoding="utf-8"
    )
    secret_note = _write_area_note(
        mixed,
        relative="areas/mirror-secret.md",
        project_name=SASE_DISPLAY,
        body=(
            "# Mirror secret\n\n"
            f"- [ ] #task mirror the secret clip {SECRET_MARKER} #agent\n"
            "  - [[file/clip-mirror-secret]]\n"
        ),
    )

    overcap = _mp4_bytes(b"o" * (17 * 1024 * 1024))
    (vid / "mirror-overcap.mp4").write_bytes(overcap)
    overcap_note = _write_area_note(
        mixed,
        relative="areas/mirror-overcap.md",
        project_name=SASE_DISPLAY,
        body=(
            "# Mirror overcap\n\n"
            f"- [ ] #task mirror the overcap video {OVERCAP_MARKER} #agent\n"
            "  - ![[vid/mirror-overcap.mp4]]\n"
        ),
    )
    return {
        "flicker": flicker_note,
        "flicker_bytes": flicker,
        "labels": labels_note,
        "label_files": {
            "image-1.png": title_png,
            "video-1.mp4": req_mp4,
            "image-2.jpg": check_jpg,
            "image-3.heic": heic,
            "image-4.svg": svg,
            "audio-1.m4a": audio,
            "pdf-1.pdf": pdf,
        },
        "secret": secret_note,
        "secret_value": secret,
        "overcap": overcap_note,
    }


def _row_for(mixed: Any, note: Path) -> Any:
    from e2e.real_sase_privacy import _request_for_note

    return _request_for_note(mixed, note)


def _bead_text(mixed: Any, project_key: str, bead_id: str) -> dict[str, Any]:
    from e2e.real_sase_privacy import _read_issue

    assert mixed.sase_root is not None
    return _read_issue(mixed, bead_id, project_key, mixed.sase_root)


def _claim_marked_agent(mixed: Any, agent_name: str) -> None:
    """Mark this process as a running worker, like the real claim driver."""
    from sase.core.agent_artifact_paths import canonical_agent_artifact_path
    from sase.core.process_identity import process_identity_token

    from e2e.real_sase_completion import upsert_agent_index_row
    from e2e.real_sase_plans import _sase_project_file

    timestamp = "20261220170000"
    artifacts = Path(
        canonical_agent_artifact_path("gh_e2e-org__sase-lab", "ace-run", timestamp)
    ).resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    meta = {
        "name": agent_name,
        "model": "codex/gpt-6",
        "source_machine": "athena",
        "hostname": "athena",
        "started_at": "2026-12-20T17:00:00+00:00",
        "project_file": str(_sase_project_file(mixed)),
        "workspace_dir": str(mixed.sase_root),
        "pid": pid,
        "process_identity": process_identity_token(pid),
    }
    (artifacts / "agent_meta.json").write_text(
        json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
    )
    (artifacts / "running.json").write_text(
        json.dumps(
            {"name": agent_name, "started_at": meta["started_at"], "pid": pid},
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    upsert_agent_index_row(artifacts, context="mirror e2e running worker index")
    worker_env = {
        "SASE_AGENT_NAME": agent_name,
        "SASE_ARTIFACTS_DIR": str(artifacts),
        "SASE_AGENT_PROJECT_FILE": str(_sase_project_file(mixed)),
        "HOSTNAME": "athena",
    }
    for key, value in worker_env.items():
        mixed.env[key] = value
        os.environ[key] = value
    for key in ("SASE_BEAD_ID", "SASE_PHASE_BEAD_ID", "SASE_EPIC_BEAD_ID"):
        mixed.env.pop(key, None)
        os.environ.pop(key, None)


def _mirror_cli(mixed: Any, locator: str) -> dict[str, Any]:
    assert mixed.sase_root is not None
    proc = mixed.cli(
        "bob", "mirror", locator, "-f", "json", cwd=mixed.sase_root, check=True
    )
    payload = json.loads(proc.stdout)
    if not isinstance(payload, dict) or not payload.get("ok"):
        raise AssertionError(f"sase bob mirror failed for {locator}: {proc.stdout!r}")
    return payload


def run_mirror_tooling_proofs(mixed: Any) -> dict[str, Any]:
    """Prove the sase-21q reproduction, every policy edge, digest, and CLI."""
    from bob_sase.ledger import LedgerState as _LedgerState
    from e2e.privacy import dump_sqlite
    from e2e.real_sase_privacy import (
        _apply_mirror_visibility,
        _bead_for,
        _mirror_slug_map,
        _prepare_attachment_sidecars,
        _read_remote_attachment,
        _set_public_ok,
        _settle_dispatch,
    )
    from e2e.real_sase_research import setup_research_sidecars
    from e2e.real_sase_sandbox import BODY_DISPLAY, SASE_DISPLAY, SASE_KEY

    sidecars = setup_research_sidecars(mixed, include_agents=True)
    _prepare_attachment_sidecars(mixed, sidecars)
    mixed.image_uploader = None
    _apply_mirror_visibility(mixed, _mirror_slug_map())
    _set_public_ok(mixed, [SASE_DISPLAY, BODY_DISPLAY])

    seeds = _seed_vault(mixed)
    secret = str(seeds["secret_value"])
    _settle_dispatch(mixed, "mirror tooling")

    # 1. The sase-21q reproduction: an embed-only video task mirrors publicly.
    flicker_req = _row_for(mixed, seeds["flicker"])
    if flicker_req.bead_id is None:
        raise AssertionError(
            f"flicker task was not drafted: {flicker_req.state} {flicker_req.reason}"
        )
    flicker_bead = _bead_for(mixed, SASE_KEY, flicker_req)
    if (
        len(flicker_bead.attachments) != 1
        or flicker_bead.attachments[0].name != "video-1.mp4"
        or flicker_bead.attachments[0].visibility != "public"
    ):
        raise AssertionError("flicker bead manifest is not one public video-1.mp4")
    flicker_remote = _read_remote_attachment(
        sidecars[SASE_KEY]["attachments-hidden"],
        hashlib.sha256(seeds["flicker_bytes"]).hexdigest(),
    )
    if flicker_remote != seeds["flicker_bytes"]:
        raise AssertionError("flicker bytes missed the public destination remote")
    flicker_issue = _bead_text(mixed, SASE_KEY, str(flicker_bead.id))
    flicker_desc = str(flicker_issue.get("description", ""))
    if "video-1.mp4" not in flicker_desc:
        raise AssertionError("flicker description missed the video label")
    if "\n- ·" in flicker_desc or "\n·\n" in flicker_desc:
        raise AssertionError("flicker description kept the fail-open placeholder")

    # Ledger and CLI digests agree on the drafted generation.
    if not flicker_req.mirror_digest or len(flicker_req.mirror_digest) != 64:
        raise AssertionError("drafted request missed its mirror digest")
    flicker_cli = _mirror_cli(mixed, flicker_req.anchor)
    if flicker_cli["mirror_digest"] != flicker_req.mirror_digest:
        raise AssertionError("sase bob mirror digest differs from the ledger")
    if flicker_cli["stored_mirror_digest"] != flicker_req.mirror_digest:
        raise AssertionError("sase bob mirror hid the stored digest")
    if flicker_cli["holds"]:
        raise AssertionError(f"flicker preview holds: {flicker_cli['holds']}")
    if set(flicker_cli["parity"]["rows"]) != {"r1"}:
        raise AssertionError(f"flicker parity rows: {flicker_cli['parity']['rows']}")

    # 2. A claim from a marked agent publishes the same attachment publicly.
    claim_mp4 = _mp4_bytes(b"claim" * 300)
    claim_note = seeds["flicker"].parent / "mirror-claim.md"
    claim_note.write_text(
        "---\n"
        'type: "[[project]]"\n'
        f"sase_project: {SASE_DISPLAY}\n"
        "---\n\n"
        "# Mirror claim\n\n"
        f"- [ ] #task mirror the claim video {CLAIM_MARKER} #agent\n"
        "  - ![[vid/mirror-claim.mp4]]\n",
        encoding="utf-8",
    )
    (mixed.vault / "vid" / "mirror-claim.mp4").write_bytes(claim_mp4)
    tasks = mixed.bob().requests().requests
    claim_tasks = [row for row in tasks if CLAIM_MARKER in (row.title or "")]
    if len(claim_tasks) != 1 or not claim_tasks[0].eligible:
        raise AssertionError(f"expected one eligible claim task, got {claim_tasks!r}")
    _claim_marked_agent(mixed, "mirror-claim-worker")
    claim_proc = mixed.cli(
        "bob", "claim", claim_tasks[0].locator, "-f", "json", cwd=mixed.sase_root
    )
    if claim_proc.returncode != 0:
        raise AssertionError(
            f"sase bob claim failed: {claim_proc.stderr or claim_proc.stdout}"
        )
    claim_result = json.loads(claim_proc.stdout)
    claim_bead_id = str(claim_result.get("bead_id") or "")
    if claim_result.get("status") != "attached" or not claim_bead_id:
        raise AssertionError(f"unexpected claim result: {claim_result}")
    claim_bead = _bead_for(mixed, SASE_KEY, claim_tasks[0])
    if (
        len(claim_bead.attachments) != 1
        or claim_bead.attachments[0].name != "video-1.mp4"
        or claim_bead.attachments[0].visibility != "public"
    ):
        raise AssertionError("claim bead did not publish the public video")
    claim_remote = _read_remote_attachment(
        sidecars[SASE_KEY]["attachments-hidden"],
        hashlib.sha256(claim_mp4).hexdigest(),
    )
    if claim_remote != claim_mp4:
        raise AssertionError("claim bytes missed the public destination remote")
    claim_issue = _bead_text(mixed, SASE_KEY, claim_bead_id)
    claim_desc = str(claim_issue.get("description", ""))

    # 3. A clip carrying a credential refuses before upload.
    secret_req = _row_for(mixed, seeds["secret"])
    if (
        secret_req.state is not _LedgerState.HELD
        or secret_req.reason != "image_refused"
    ):
        raise AssertionError(
            f"secret clip did not hold image_refused: "
            f"{secret_req.state} {secret_req.reason}"
        )
    if secret_req.mirror_digest is not None:
        raise AssertionError("a held request must not record a mirror digest")

    # 4. An over-cap file holds instead of attaching privately.
    overcap_req = _row_for(mixed, seeds["overcap"])
    if (
        overcap_req.state is not _LedgerState.HELD
        or overcap_req.reason != "attachment_too_large"
    ):
        raise AssertionError(
            f"over-cap file did not hold attachment_too_large: "
            f"{overcap_req.state} {overcap_req.reason}"
        )

    # 5. HEIC, SVG, audio, PDF, and title/req/checklist labels all attach.
    labels_req = _row_for(mixed, seeds["labels"])
    if labels_req.bead_id is None:
        raise AssertionError("labels task was not drafted")
    labels_bead = _bead_for(mixed, SASE_KEY, labels_req)
    names = sorted(item.name for item in labels_bead.attachments)
    if names != [
        "audio-1.m4a",
        "image-1.png",
        "image-2.jpg",
        "image-3.heic",
        "image-4.svg",
        "pdf-1.pdf",
        "video-1.mp4",
    ]:
        raise AssertionError(f"labels manifest mismatch: {names}")
    if any(item.visibility != "public" for item in labels_bead.attachments):
        raise AssertionError("labels attachments are not all public")
    for name, data in seeds["label_files"].items():
        remote = _read_remote_attachment(
            sidecars[SASE_KEY]["attachments-hidden"],
            hashlib.sha256(data).hexdigest(),
        )
        if remote != data:
            raise AssertionError(f"{name} bytes missed the public remote")
    labels_issue = _bead_text(mixed, SASE_KEY, str(labels_bead.id))
    labels_desc = str(labels_issue.get("description", ""))
    for name in seeds["label_files"]:
        if name not in labels_desc:
            raise AssertionError(f"labels description missed {name}")

    # 6. Privacy sweep: no vault syntax, paths, or secret across surfaces.
    from bob_sase.ledger.rows import ledger_path

    ledger_dump = json.dumps(dump_sqlite(ledger_path(mixed.env)))
    surfaces = {
        "flicker description": flicker_desc,
        "labels description": labels_desc,
        "claim description": claim_desc,
        "flicker cli": json.dumps(flicker_cli),
        "ledger": ledger_dump,
    }
    forbidden = ["[[", "areas/", "img/", "vid/", "file/", secret, "mirror-secret"]
    for label, text in surfaces.items():
        for marker in forbidden:
            if marker in text:
                raise AssertionError(f"{label} leaked {marker!r}")

    return {
        "flicker_public_video": True,
        "flicker_bytes_identical": True,
        "flicker_no_placeholder": True,
        "digest_persisted": True,
        "cli_digest_matches_ledger": True,
        "claim_public_video": True,
        "claim_bytes_identical": True,
        "secret_clip_refused_before_upload": True,
        "overcap_holds": True,
        "heic_svg_audio_pdf_labels": True,
        "labels_bytes_identical": True,
        "privacy_sweep": True,
    }
