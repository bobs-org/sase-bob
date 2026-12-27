"""Real-binary proofs for the mirror-tooling phase: digest, CLI, and edges."""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
from pathlib import Path
from typing import Any

FLICKER_MARKER = "mirror-flicker-proof"
LABELS_MARKER = "mirror-labels-proof"
SECRET_MARKER = "mirror-secret-proof"
OVERCAP_MARKER = "mirror-overcap-proof"
CLAIM_MARKER = "mirror-claim-proof"
DRAWERS_MARKER = "mirror-drawers-proof"

#: A task with loose notes around its drawers. The last title looks like no heading. Two
#: drawers have code with a line that does, once in a language that looks like prose.
DRAWER_ROWS = """\
  - [ ] Keep the order of the headings
  - Loose above the drawers
  - **The Goal**
    - All of the badges have one color
      - Even the small ones
    - They fit on one line
    ~~~foo```bar
    echo again

    Notes:
    ~~~
  - **Notes**
    - Filed under Notes
  - **what's next, and who does it?**
    - Ask the gardener
    ```sh
    echo first

    Notes:
    ```
  - Loose below the drawers
"""
#: The sections it has on its bead, in order.
DRAWER_PARTS = (
    ("Requirements", "1. [ ] Keep the order of the headings"),
    (
        "Notes",
        "- Loose above the drawers\n- Filed under Notes\n- Loose below the drawers",
    ),
    (
        "The Goal",
        "- All of the badges have one color\n  - Even the small ones\n"
        "- They fit on one line\n```foo```bar\necho again\n\nNotes:\n```",
    ),
    (
        "what's next, and who does it?",
        "- Ask the gardener\n```sh\necho first\n\nNotes:\n```",
    ),
)

SECRET_ENV_VAR = "E2E_MIRROR_SECRET"
SECRET_FALLBACK = "e2e-mirror-secret-7f3a9c"

#: A linked task to copy, and one whose copy the secret scan refuses.
LINKED_TEXT = "Start with the roses"
LINKED_ROWS = (
    "“Plan the beds”\n  ready · snapshot: linked-plan-beds.md",
    "“Label the shed”\n  ready · not copied",
)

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
    return _mp4_bytes(b"photo").replace(b"isom", b"heic")


def _mirror_secret() -> str:
    return os.environ[SECRET_ENV_VAR]


def _seed_vault(mixed: Any) -> dict[str, Any]:
    from e2e.real_sase_privacy import _jpeg_bytes, _png_bytes, _write_area_note
    from e2e.real_sase_sandbox import SASE_DISPLAY

    vault = mixed.vault
    secret = _mirror_secret()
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
            "  - 🪢 **LINKS:** [[#^plan-beds]] • [[#^label-shed]]\n"
            "- [ ] #task Plan the beds ^plan-beds\n"
            f"  - {LINKED_TEXT}\n"
            "- [ ] #task Label the shed ^label-shed\n"
            f"  - The code is {secret}\n"
        ),
    )

    title_png = _png_bytes((10, 25, 30))
    req_mp4 = _mp4_bytes(b"req" * 300)
    check_jpg = _jpeg_bytes()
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
            "  - Checklist\n"
            "    - [ ] check labels ![[img/mirror-check.jpg]]\n"
            "  - ![[img/mirror-brand.heic]]\n"
            "  - ![[img/mirror-vector.svg]]\n"
            "  - ![[vid/mirror-note.m4a]]\n"
            "  - ![[file/mirror-doc.pdf]]\n"
        ),
    )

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
    drawers_note = _write_area_note(
        mixed,
        relative="areas/mirror-drawers.md",
        project_name=SASE_DISPLAY,
        body=(
            "# Mirror drawers\n\n"
            f"- [ ] #task mirror the drawers {DRAWERS_MARKER} #agent\n{DRAWER_ROWS}"
        ),
    )
    return {
        "drawers": drawers_note,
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
        "SASE_AGENT_TIMESTAMP": timestamp,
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


def _check_linked_copy(issue: dict[str, Any], sidecar: Path) -> None:
    """The bead's last note holds one public copy, and only that file is named."""
    from bob_sase.linked_copies import COPY_INTRO
    from bob_sase.sase_api import LINKED_COPIES_LEAD
    from e2e.real_sase_privacy import _read_remote_attachment

    section = str(issue["task_type_fields"]["linked_tasks"])
    for row in LINKED_ROWS:
        if row not in section:
            raise AssertionError(f"linked row is missing: {row!r} in {section!r}")
    own, linked = issue["notes"]
    if [item["name"] for item in own["attachments"]] != ["video-1.mp4"]:
        raise AssertionError("the task's own note changed")
    if not str(linked["text"]).startswith(f"{LINKED_COPIES_LEAD}\n"):
        raise AssertionError("the copies have no note of their own")
    (item,) = linked["attachments"]
    if (item["name"], item["visibility"]) != ("linked-plan-beds.md", "public"):
        raise AssertionError("the linked copy is not one public file")
    copied = _read_remote_attachment(sidecar, str(item["sha256"]))
    if copied is None or not copied.decode().startswith(f"{COPY_INTRO}\n"):
        raise AssertionError("the linked copy missed the public remote")
    if LINKED_TEXT not in copied.decode() or _mirror_secret() in copied.decode():
        raise AssertionError("the linked copy has the wrong text")


def _check_drawers(
    mixed: Any, issue: dict[str, Any], shown: dict[str, Any], request: Any
) -> None:
    """Each drawer is a section of its own, in all that sase shows of the bead.

    ``issue`` is the bead as a worker reads it, and ``shown`` is what
    ``sase bob mirror`` says of the same task.
    """
    from e2e.real_sase_privacy import _refresh_page, without_part_header
    from e2e.real_sase_sandbox import SASE_KEY

    (section,) = [
        item for item in issue["task_type_sections"] if item["field"] == "bob_task"
    ]
    task = str(issue["task_type_fields"]["bob_task"])
    if section["value"] != task or shown["render"] != task:
        raise AssertionError("the bead's section and the mirror differ in their text")
    if section.get("parts") != shown["parts"]:
        raise AssertionError(f"sase split the task otherwise: {section.get('parts')}")
    top, *rest = without_part_header(section["parts"], request)
    if DRAWERS_MARKER not in top["text"]:
        raise AssertionError("the first part is not the title")
    if rest != [{"heading": name, "text": text} for name, text in DRAWER_PARTS]:
        raise AssertionError(f"wrong sections: {rest}")

    read = mixed.cli(
        *("bead", "read", str(issue["id"]), "-P", SASE_KEY),
        *("-r", "Verify the drawers of a Bob task"),
        cwd=mixed.sase_root,
        check=True,
    ).stdout
    # The code blocks take three backticks, so the fence around the task takes four.
    quoted = "\n".join(f"  {line}" if line else "" for line in task.split("\n"))
    if not re.search(rf"^ *````\w*\n{re.escape(quoted)}\n *````$", read, re.MULTILINE):
        raise AssertionError("bead read does not quote the task as it is")

    page = _refresh_page(mixed, str(issue["id"]), mixed.sase_root, mixed.sase_beads_dir)
    _, _, body = page.partition("\n## Bob Task\n")
    body, _, _ = body.partition("\n## ")
    headings = [line for line in body.splitlines() if line.startswith("#")]
    if headings != [f"### {name}" for name, _ in DRAWER_PARTS]:
        raise AssertionError(f"wrong headings on the bead page: {headings}")
    for name, text in DRAWER_PARTS:
        _, _, below = body.partition(f"\n### {name}\n")
        below, _, _ = below.partition("\n### ")
        for line in text.split("\n"):
            if line.strip("`") and line.strip() not in below:
                raise AssertionError(f"{line!r} is not under {name!r} on the page")


def run_mirror_tooling_proofs(mixed: Any) -> dict[str, Any]:
    """Prove the sase-21q reproduction, every policy edge, digest, and CLI."""
    from sase.bead.sync import refresh_bead_store

    from bob_sase.ledger import LedgerState as _LedgerState
    from e2e.privacy import dump_sqlite
    from e2e.real_sase_privacy import (
        _apply_mirror_visibility,
        _bead_for,
        _mirror_slug_map,
        _prepare_attachment_sidecars,
        _read_remote_attachment,
        _set_allow_public,
        _settle_dispatch,
        without_part_header,
        without_task_header,
    )
    from e2e.real_sase_research import setup_research_sidecars
    from e2e.real_sase_sandbox import BODY_KEY, SASE_DISPLAY, SASE_KEY

    sidecars = setup_research_sidecars(mixed, include_agents=True)
    _prepare_attachment_sidecars(mixed, sidecars)
    mixed.image_uploader = None
    _apply_mirror_visibility(mixed, _mirror_slug_map())
    _set_allow_public(mixed, True)

    seeds = _seed_vault(mixed)
    secret = str(seeds["secret_value"])
    _settle_dispatch(mixed, "mirror tooling")
    assert mixed.sase_beads_dir is not None
    refresh_bead_store(mixed.sase_beads_dir)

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
    flicker_task = str(flicker_issue["task_type_fields"]["bob_task"])
    if "video-1.mp4" not in flicker_task:
        raise AssertionError("flicker task missed the video label")
    _check_linked_copy(flicker_issue, sidecars[SASE_KEY]["attachments-hidden"])
    if "\n- ·" in flicker_task or "\n·\n" in flicker_task:
        raise AssertionError("flicker task kept the fail-open placeholder")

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
    if flicker_cli["parity"]["rows"] != {"r1": "rendered"}:
        raise AssertionError(f"flicker parity rows: {flicker_cli['parity']['rows']}")

    # A same-size edit must change only the computed digest, without
    # changing the stored one or publishing the new bytes.
    video = mixed.vault / "vid/mirror-flicker.mp4"
    changed = _mp4_bytes(_VIDEO_PAYLOAD[::-1])
    video.write_bytes(changed)
    try:
        edited = _mirror_cli(mixed, flicker_req.anchor)
        assert edited["render"] == flicker_cli["render"]
        assert edited["mirror_digest"] != flicker_req.mirror_digest
        assert edited["stored_mirror_digest"] == flicker_req.mirror_digest
        assert (
            _read_remote_attachment(
                sidecars[SASE_KEY]["attachments-hidden"],
                hashlib.sha256(changed).hexdigest(),
            )
            is None
        )
    finally:
        video.write_bytes(seeds["flicker_bytes"])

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
        "  - ![[vid/mirror-claim.mp4]]\n"
        "  - 🪢 **LINKS:** [[mirror-flicker#^plan-beds]]"
        " • [[mirror-flicker#^label-shed]]\n",
        encoding="utf-8",
    )
    (mixed.vault / "vid" / "mirror-claim.mp4").write_bytes(claim_mp4)
    tasks = mixed.bob().requests().requests
    claim_tasks = [row for row in tasks if CLAIM_MARKER in row.snapshot.title]
    if len(claim_tasks) != 1 or not claim_tasks[0].eligible:
        raise AssertionError(f"expected one eligible claim task, got {claim_tasks!r}")
    _claim_marked_agent(mixed, "mirror-claim-worker")
    # The claim runs in a separate interpreter. Share the sandbox's explicit
    # attachment remote visibility there too, without probing real remotes.
    # The agent subprocess drops GIT_SSH_COMMAND. Its default ssh must
    # still use the isolated Git transport for these disposable remotes.
    (mixed.root / "tools-bin" / "ssh").symlink_to("git-ssh")
    hooks = mixed.root / "claim-hooks"
    hooks.mkdir()
    (hooks / "sitecustomize.py").write_text(
        f"""from sase.bead.attachments import remote_visibility
visibility = {_mirror_slug_map()!r}
def probe(remote):
    slug = remote.removeprefix("git@github.com:").removesuffix(".git")
    return visibility.get(slug, "unknown").lower()
remote_visibility.set_remote_visibility_prober(probe)
""",
        encoding="utf-8",
    )
    mixed.env["PYTHONPATH"] = str(hooks)
    # The claim's own scan has to know the secret that a linked task holds.
    mixed.env[SECRET_ENV_VAR] = secret
    try:
        claim_proc = mixed.cli(
            "bob", "claim", claim_tasks[0].locator, "-f", "json", cwd=mixed.sase_root
        )
    finally:
        mixed.env.pop("PYTHONPATH")
        mixed.env.pop(SECRET_ENV_VAR)
    if claim_proc.returncode != 0:
        raise AssertionError(
            f"sase bob claim failed: {claim_proc.stderr or claim_proc.stdout}"
        )
    claim_result = json.loads(claim_proc.stdout)
    if "attachment publish" in str(claim_result.get("delivery_instructions")):
        raise AssertionError("claim offered a publish gate for public media")
    claim_bead_id = str(claim_result.get("bead_id") or "")
    if claim_result.get("status") != "attached" or not claim_bead_id:
        raise AssertionError(f"unexpected claim result: {claim_result}")
    refresh_bead_store(mixed.sase_beads_dir)
    claim_req = _row_for(mixed, claim_note)
    if claim_req.bead_id != claim_bead_id:
        raise AssertionError("claim result and ledger differ")
    claim_bead = _bead_for(mixed, SASE_KEY, claim_req)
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
    claim_task = str(claim_issue["task_type_fields"]["bob_task"])
    _check_linked_copy(claim_issue, sidecars[SASE_KEY]["attachments-hidden"])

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
    if secret_req.bead_id is not None or secret_req.mirror_digest is not None:
        raise AssertionError("a held request must not record a mirror digest")

    clip_bytes = (mixed.vault / "file/clip-mirror-secret.md").read_bytes()
    for remote in (
        sidecars[SASE_KEY]["attachments-hidden"],
        sidecars[BODY_KEY]["attachments-private"],
    ):
        if (
            _read_remote_attachment(remote, hashlib.sha256(clip_bytes).hexdigest())
            is not None
        ):
            raise AssertionError("secret clip reached an attachment remote")

    # 4. An over-cap file holds instead of attaching privately.
    overcap_req = _row_for(mixed, seeds["overcap"])
    if (
        overcap_req.state is not _LedgerState.HELD
        or overcap_req.reason != "attachment_too_large"
        or overcap_req.bead_id is not None
        or overcap_req.mirror_digest is not None
    ):
        raise AssertionError(
            f"over-cap file did not hold attachment_too_large: "
            f"{overcap_req.state} {overcap_req.reason}"
        )

    # 5. HEIC, SVG, audio, PDF, and title/req/checklist labels all attach.
    labels_req = _row_for(mixed, seeds["labels"])
    if labels_req.bead_id is None:
        raise AssertionError(
            f"labels task was not drafted: {labels_req.state} {labels_req.reason}"
        )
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
    labels_task = str(labels_issue["task_type_fields"]["bob_task"])
    for line in (
        "title labels image-1.png",
        "1. [ ] req labels video-1.mp4",
        "  - [ ] check labels image-2.jpg",
    ):
        if line not in labels_task:
            raise AssertionError(f"attachment label misplaced: {line}")
    for name in seeds["label_files"]:
        if name not in labels_task:
            raise AssertionError(f"labels task missed {name}")

    # 6. A task with drawers shows each one as a section.
    drawers_req = _row_for(mixed, seeds["drawers"])
    if drawers_req.bead_id is None:
        raise AssertionError(
            f"drawers task was not drafted: {drawers_req.state} {drawers_req.reason}"
        )
    drawers_issue = _bead_text(mixed, SASE_KEY, str(drawers_req.bead_id))
    drawers_cli = _mirror_cli(mixed, drawers_req.anchor)
    _check_drawers(mixed, drawers_issue, drawers_cli, drawers_req)
    drawers_task = str(drawers_issue["task_type_fields"]["bob_task"])

    # 7. Privacy sweep: no vault syntax, paths, or secret across surfaces.
    from bob_sase.ledger.rows import ledger_path

    ledger = dump_sqlite(ledger_path(mixed.env))
    # Anchor, residence and block_id are the ledger's local task identity.
    # Check every value against this fixture before scanning all other fields.
    expected = {
        note.relative_to(mixed.vault).as_posix()
        for note in (
            claim_note,
            *(seeds[k] for k in ("flicker", "labels", "secret", "overcap", "drawers")),
        )
    }
    for table, field in (("observations", "locator"), ("requests", "anchor")):
        for row in ledger[table]:
            residence = row.pop("residence")
            block_id = row.pop("block_id")
            assert residence in expected
            assert isinstance(block_id, str) and re.fullmatch("[a-z0-9-]+", block_id)
            assert row.pop(field) == f"{residence}#^{block_id}"
    # A linked task is known by its locator too, and by the file that copies it. The one
    # whose copy the secret scan refused has no file. Two tasks here link to both.
    home = seeds["flicker"].relative_to(mixed.vault).as_posix()
    linked = [
        (row.pop("locator"), row.pop("file"), row.pop("bead_id"))
        for row in ledger["linked_targets"]
    ]
    assert linked == 2 * [
        (f"{home}#^plan-beds", "linked-plan-beds.md", None),
        (f"{home}#^label-shed", None, None),
    ], linked
    if len(ledger["requests"]) != len(expected) or not ledger["observations"]:
        raise AssertionError("missing ledger evidence")
    ledger_dump = json.dumps(ledger)
    surfaces = {
        "flicker task": without_task_header(flicker_task, flicker_req),
        "labels task": without_task_header(labels_task, labels_req),
        "claim task": without_task_header(claim_task, claim_req),
        "drawers task": without_task_header(drawers_task, drawers_req),
        "descriptions": "\n".join(
            str(issue["description"])
            for issue in (flicker_issue, labels_issue, claim_issue, drawers_issue)
        ),
        "flicker cli": json.dumps(
            {
                **flicker_cli,
                "render": without_task_header(flicker_cli["render"], flicker_req),
                "parts": without_part_header(flicker_cli["parts"], flicker_req),
            }
        ),
        "ledger": ledger_dump,
        "claim result": json.dumps(claim_result),
        "notes": json.dumps(
            [bead.initial_note for bead in (flicker_bead, claim_bead, labels_bead)]
        ),
        "gates": "\n".join(
            part
            for req in (flicker_req, labels_req)
            for part in mixed.gates.presentation(req.gate_request_id)
        ),
        "cli errors": json.dumps([call["stderr"] for call in mixed._cli_calls]),
        "logs": "\n".join(
            p.read_text(errors="replace")
            for p in (mixed.root / "logs").rglob("*")
            if p.is_file()
        ),
    }
    forbidden = ["[[", "areas/", "img/", "vid/", "file/", secret, "mirror-secret"]
    assert surfaces["gates"]
    for label, text in surfaces.items():
        for number, marker in enumerate(forbidden):
            if marker in text:
                raise AssertionError(f"{label} leaked forbidden marker {number}")

    return {
        "flicker_public_video": True,
        "flicker_bytes_identical": True,
        "flicker_no_placeholder": True,
        "digest_persisted": True,
        "cli_digest_matches_ledger": True,
        "claim_public_video": True,
        "claim_bytes_identical": True,
        "linked_task_copied": True,
        "secret_clip_refused_before_upload": True,
        "overcap_holds": True,
        "heic_svg_audio_pdf_labels": True,
        "labels_bytes_identical": True,
        "drawers_are_sections": True,
        "privacy_sweep": True,
    }
