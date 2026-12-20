"""Real-binary E2E proofs for v2 ``sase_block`` dispatch (phase 4).

Runs against a debug ``bob`` and the real source ``sase`` / ``sase-core`` in
the enforced mixed sandbox (private ``body``, public ``sase``). Each proof
writes vault task notes with direct-child ``sase`` fences, ticks the real
dispatch loop, and checks ledger, bead, gate, and privacy surfaces.

Proofs:

1. ``blocks_dispatch``: modifier-only, planning, and declared-swarm blocks
   settle, draft beads carrying the exact block/digest/size/linker, and
   compile through real ``compile_sase_block_task_prompt``.
2. ``project_override``: a private note whose block overrides to the public
   project is refused (``private_source``) with zero sentinel leakage; valid
   private overrides route; unknown/disabled/multi-project overrides refuse.
3. ``malformed``: unclosed and duplicate blocks refuse with rows, zero beads.
4. ``cmdsub_gate``: a ``$(...)`` block under approved authority is never
   granted; it receives an individual confirmation gate whose preview holds
   the raw text plus digests, and launches only after answering ``launch``.
5. ``digest_race``: editing the vault block (or bead field) after staging
   holds admission as ``changed`` with zero launches.
6. ``dual_read``: legacy tags still dispatch; tag-plus-block refuses.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


def _sase_digest(text: str) -> str:
    return f"sha256:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"


def _write_note(
    mixed: Any,
    *,
    stem: str,
    project_name: str,
    lines: list[str],
) -> Path:
    note_path = mixed.vault / "areas" / f"{stem}.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        "---\n"
        'type: "[[project]]"\n'
        f"sase_project: {project_name}\n"
        "---\n\n"
        f"# {project_name}\n\n" + "".join(lines)
    )
    note_path.write_text(body, encoding="utf-8")
    return note_path


def _fenced_block(task: str, block: str) -> str:
    return f"{task}  ```sase\n{block}  ```\n"


def _tick(mixed: Any, label: str) -> Any:
    result = mixed.tick()
    if result.errors:
        raise AssertionError(f"{label} tick failed: {result.errors}")
    return result


def _settle(mixed: Any, label: str) -> None:
    _tick(mixed, f"{label} observe")
    mixed.advance(61)
    _tick(mixed, f"{label} dispatch")


def _request_with_block_text(mixed: Any, needle: str) -> Any:
    """The ledger request whose bead carries a block containing ``needle``."""
    for request in mixed.requests():
        if not request.sase_block_digest or request.bead_id is None:
            continue
        bead = mixed.beads.bead(request.destination.key, str(request.bead_id))
        if bead is None:
            continue
        text = (bead.fields or {}).get("sase_block")
        if isinstance(text, str) and needle in text:
            return request
    detail = [(r.bead_id, r.sase_block_digest) for r in mixed.requests()]
    raise AssertionError(f"no dispatched block contains {needle!r}: {detail}")


def _warning_rows(note_path: Path) -> list[str]:
    return [
        line
        for line in note_path.read_text(encoding="utf-8").splitlines()
        if "AGENT:" in line
    ]


def _prove_blocks_dispatch(mixed: Any) -> dict[str, Any]:
    """Modifier, plan, and research-swarm blocks dispatch with exact beads."""
    blocks = {
        "modifier": "%m:@xlarge\n",
        "plan": "#plan\n",
        "swarm": "#research_swarm(linker=true) Investigate caching\n",
    }
    lines = [
        _fenced_block(f"- [ ] #task Sase block {name} errand #agent\n", text)
        for name, text in blocks.items()
    ]
    note_path = _write_note(
        mixed, stem="sase-blocks", project_name=mixed.sase_name, lines=lines
    )
    _settle(mixed, "sase blocks")
    requests = [r for r in mixed.requests() if r.bead_id]
    by_mode = {r.mode: r for r in requests if r.sase_block_digest}
    for mode in ("direct", "plan", "research"):
        if mode not in by_mode:
            detail = [(r.mode, r.sase_block_digest) for r in mixed.requests()]
            raise AssertionError(f"sase-block {mode} did not dispatch: {detail}")
    from bob_sase.models import sase_block_digest as model_digest

    bead_proofs: dict[str, Any] = {}
    for name, mode in (("modifier", "direct"), ("plan", "plan"), ("swarm", "research")):
        authored = blocks[name]
        request = by_mode[mode]
        bead = mixed.beads.bead(mixed.sase_key, str(request.bead_id))
        if bead is None:
            raise AssertionError(f"{name} bead is not durable")
        fields = bead.fields or {}
        text = fields.get("sase_block")
        if not isinstance(text, str) or not text:
            raise AssertionError(f"{name} bead lost its sase_block text")
        if text.strip() != authored.strip():
            raise AssertionError(f"{name} bead text drifted: {text!r}")
        if request.sase_block_digest != _sase_digest(text):
            raise AssertionError(f"{name} digest mismatch: {request.sase_block_digest}")
        if request.sase_block_digest != model_digest(text):
            raise AssertionError(f"{name} model digest mismatch")
        if fields.get("sase_block_digest") != request.sase_block_digest:
            raise AssertionError(f"{name} bead digest does not match the request")
        expected_size = "large" if mode == "plan" else "medium"
        if request.effective_size != expected_size:
            raise AssertionError(f"{name} size {request.effective_size!r}")
        if mode == "research" and not request.research_linker:
            raise AssertionError("swarm bead lost its linker flag")
        bead_proofs[name] = {
            "bead_id": str(request.bead_id),
            "mode": mode,
            "size": request.effective_size,
            "research_linker": bool(request.research_linker),
        }
        if mode == "direct" and request.requires_cmdsub_gate:
            raise AssertionError("plain block must not require a cmdsub gate")
    _compile_proof(mixed, by_mode["direct"])
    return {
        "note": "areas/sase-blocks.md",
        "beads": bead_proofs,
        "note_path": str(note_path),
    }


def _compile_proof(mixed: Any, request: Any) -> None:
    """Compile one dispatched block through the real sase work compiler."""
    from types import SimpleNamespace

    from sase.bead.model import IssueType, PhaseSize
    from sase.bead.work_sase_block import compile_sase_block_task_prompt
    from sase.bead.work_types import VCSLaunchContext

    bead = mixed.beads.bead(mixed.sase_key, str(request.bead_id))
    if bead is None:
        raise AssertionError("compile proof bead is missing")
    text = (bead.fields or {}).get("sase_block")
    if not isinstance(text, str) or not text:
        raise AssertionError("compile proof bead has no sase_block text")
    size = PhaseSize.LARGE if request.effective_size == "large" else PhaseSize.MEDIUM
    issue = SimpleNamespace(
        id=str(request.bead_id),
        issue_type=IssueType.TASK,
        task_type="bob",
        task_type_fields={"sase_block": text},
        model=None,
        size=size,
    )
    compiled = compile_sase_block_task_prompt(
        issue,
        vcs_context=VCSLaunchContext(vcs_workflow="git", project_name=mixed.sase_key),
        macro_project=mixed.sase_key,
        dry_run=True,
    )
    if not compiled.query or "%id(!" not in compiled.query:
        raise AssertionError("real sase_block compiler returned an empty prompt")


def _prove_project_override(mixed: Any) -> dict[str, Any]:
    """Private-to-public refusal without leakage; other overrides fail closed."""
    from e2e.privacy import PRIVATE_SOURCE_MARKER, scan_strict_blobs

    sentinel = PRIVATE_SOURCE_MARKER
    cases = {
        "override-public": (
            f"- [ ] #task Override to public {sentinel} #agent\n"
            f"  ```sase\n  +{mixed.sase_key}\n  ```\n"
        ),
        "override-unknown": (
            "- [ ] #task Override to unknown project #agent\n"
            "  ```sase\n  +no-such-project-xyz\n  ```\n"
        ),
        "override-multi": (
            "- [ ] #task Override to two projects #agent\n"
            f"  ```sase\n  +{mixed.body_key}\n  +{mixed.sase_key}\n  ```\n"
        ),
    }
    config_path = mixed.home / ".config" / "sase" / "sase.yml"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["bob_sase"]["private_sources"] = ["sase-override-priv"]
    config_path.write_text(json.dumps(config) + "\n", encoding="utf-8")
    from sase.config.core import clear_config_cache

    clear_config_cache()
    note_path = mixed.vault / "sase-override-priv.md"
    note_path.write_text(
        "---\n"
        'type: "[[project]]"\n'
        "---\n\n"
        "# Override privacy root\n\n" + "".join(cases.values()),
        encoding="utf-8",
    )
    _settle(mixed, "override refusal")
    rows = _warning_rows(note_path)
    if len(rows) < 3:
        raise AssertionError(f"expected 3 override refusals, got: {rows}")
    texts = "\n".join(rows)
    for needle in ("is a private source", "names no project"):
        if needle not in texts:
            raise AssertionError(f"override refusals miss {needle}: {rows}")
    if "more than one +project" not in texts and "ambiguous" not in texts:
        raise AssertionError(f"multi-project override did not refuse: {rows}")
    before = {str(r.bead_id) for r in mixed.requests() if r.bead_id}
    _settle(mixed, "override stillness")
    after = {str(r.bead_id) for r in mixed.requests() if r.bead_id}
    if after - before:
        raise AssertionError("refused overrides drafted beads on retick")
    blobs = mixed.output_blobs()
    hits = scan_strict_blobs(blobs)
    if [h for h in hits if h.marker == sentinel]:
        raise AssertionError("private override marker leaked to shared output")
    valid = _write_note(
        mixed,
        stem="sase-override-valid",
        project_name=mixed.sase_name,
        lines=[
            f"- [ ] #task Valid override to {mixed.body_name} #agent\n"
            f"  ```sase\n  +{mixed.body_key}\n  ```\n",
        ],
    )
    _settle(mixed, "valid override")
    routed = [r for r in mixed.requests() if r.destination.key == mixed.body_key]
    if not routed:
        raise AssertionError("valid +project override did not route")
    return {"refusal_rows": len(rows), "valid_note": str(valid)}


def _prove_malformed(mixed: Any) -> dict[str, Any]:
    """Unclosed and duplicate blocks refuse with rows and draft zero beads."""
    unclosed_path = _write_note(
        mixed,
        stem="sase-malformed-unclosed",
        project_name=mixed.sase_name,
        lines=[
            "- [ ] #task Unclosed sase block errand #agent\n",
            "  ```sase\n",
            "  #plan\n",
        ],
    )
    duplicate_path = _write_note(
        mixed,
        stem="sase-malformed-duplicate",
        project_name=mixed.sase_name,
        lines=[
            "- [ ] #task Duplicate sase block errand #agent\n",
            "  ```sase\n",
            "  #plan\n",
            "  ```\n",
            "  ```sase\n",
            "  #plan\n",
            "  ```\n",
        ],
    )
    before = {str(r.bead_id) for r in mixed.requests() if r.bead_id}
    _settle(mixed, "malformed")
    rows = _warning_rows(unclosed_path) + _warning_rows(duplicate_path)
    if len(rows) < 2:
        raise AssertionError(f"expected 2 malformed refusals, got: {rows}")
    texts = "\n".join(rows)
    for needle in ("its sase block is not closed", "more than one sase block"):
        if needle not in texts and "cannot be read" not in texts:
            raise AssertionError(f"malformed refusals miss {needle}: {rows}")
    after = {str(r.bead_id) for r in mixed.requests() if r.bead_id}
    if after - before:
        raise AssertionError("malformed blocks drafted beads")
    return {"refusal_rows": len(rows)}


def _prove_cmdsub_gate(mixed: Any) -> dict[str, Any]:
    """A $(...) block is never granted; it launches only via its own gate."""
    from e2e.real_sase_authority import enable_approved_launch, handoff_cli

    drained: list[str] = []
    for request in mixed.requests():
        gate_id = request.gate_request_id
        if gate_id and mixed.gates.state(str(gate_id)) == "pending":
            outcome = mixed.answer_launch(str(gate_id))
            status = getattr(outcome, "status", "")
            detail = getattr(outcome, "detail", "")
            if status != "ok" and "already answered" not in str(detail):
                raise AssertionError(f"drain Launch answer failed: {outcome!r}")
            drained.append(str(request.bead_id))
    _settle(mixed, "drain earlier gates")
    enable_approved_launch(mixed)
    applied = handoff_cli(mixed, "apply")
    if applied.get("status") != "ok" or applied.get("authority") != "approved":
        raise AssertionError(f"approved launch handoff failed: {applied}")
    block = "#plan\nRUN ::= $(echo hi)\n"
    _write_note(
        mixed,
        stem="sase-cmdsub",
        project_name=mixed.sase_name,
        lines=[
            _fenced_block("- [ ] #task Cmdsub sase block errand #agent\n", block),
        ],
    )
    _settle(mixed, "cmdsub stage")
    request = _request_with_block_text(mixed, "$(echo hi)")
    digest = str(request.sase_block_digest)
    if not request.requires_cmdsub_gate:
        raise AssertionError("cmdsub block missed its gate flag")
    if request.bead_id is None:
        raise AssertionError("cmdsub block has no bead")
    submits_before = list(mixed.submit_attempts)
    _settle(mixed, "cmdsub approved stillness")
    if len(mixed.submit_attempts) != len(submits_before):
        raise AssertionError("approved authority granted a $(...) block")
    gate_id = str(request.gate_request_id or "")
    if not gate_id:
        raise AssertionError("cmdsub block has no confirmation gate")
    presentation = mixed.gates.presentation(gate_id)
    rendered = "\n".join(presentation)
    if "Confirm $(...) launch" not in rendered or digest not in rendered:
        raise AssertionError(f"cmdsub gate notes miss title/digest: {rendered!r}")
    from sase.notification_gates.paths import bundle_paths as _bundle_paths

    bundle = _bundle_paths("custom", gate_id)
    try:
        gate_data = json.loads(bundle.request.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AssertionError(f"cmdsub gate bundle unreadable: {exc}") from exc
    raw_texts: list[str] = []
    resources = gate_data.get("resources", [])
    if not isinstance(resources, list):
        raise AssertionError("cmdsub gate bundle has no resources list")
    for resource in resources:
        if not isinstance(resource, dict) or resource.get("role") != "preview":
            continue
        content = resource.get("content")
        if isinstance(content, str):
            raw_texts.append(content)
            continue
        path = resource.get("path")
        if isinstance(path, str) and path:
            preview_file = bundle.root / path
            if preview_file.is_file():
                raw_texts.append(preview_file.read_text(encoding="utf-8"))
    preview = "\n".join(raw_texts)
    if block.strip() not in preview or digest not in preview:
        raise AssertionError("cmdsub preview resource misses raw block/digest")
    outcome = mixed.answer_launch(gate_id)
    if getattr(outcome, "status", "") != "ok":
        raise AssertionError("cmdsub Launch answer failed")
    _settle(mixed, "cmdsub launch")
    if len(mixed.submit_attempts) <= len(submits_before):
        raise AssertionError("answered cmdsub gate did not launch")
    return {
        "bead_id": str(request.bead_id),
        "gate_id": gate_id,
        "drained_gates": len(drained),
    }


def _prove_digest_race(mixed: Any) -> dict[str, Any]:
    """Post-approval edits hold admission as changed with zero launches."""
    block = "#plan\nRace the digest gate\n"
    note_path = _write_note(
        mixed,
        stem="sase-race",
        project_name=mixed.sase_name,
        lines=[_fenced_block("- [ ] #task Race sase block errand #agent\n", block)],
    )
    _settle(mixed, "race stage")
    raced = _request_with_block_text(mixed, "Race the digest gate")
    if raced.bead_id is None:
        raise AssertionError("race block did not stage")
    submits_before = list(mixed.submit_attempts)
    text = note_path.read_text(encoding="utf-8")
    edited = text.replace("Race the digest gate\n", "Race the digest gate revised\n")
    if edited == text:
        raise AssertionError("race edit did not change the vault note")
    note_path.write_text(edited, encoding="utf-8")
    _tick(mixed, "race edited")
    gate_id = str(raced.gate_request_id or "")
    if not gate_id:
        raise AssertionError("race block has no confirmation gate")
    mixed.answer_launch(gate_id)
    _tick(mixed, "race held")
    if len(mixed.submit_attempts) != len(submits_before):
        raise AssertionError("edited sase_block launched instead of holding")
    fresh = [r for r in mixed.requests() if r.bead_id == raced.bead_id]
    if not fresh or str(fresh[0].state) != "held":
        detail = [(r.bead_id, str(r.state)) for r in mixed.requests()]
        raise AssertionError(f"edited block did not hold as changed: {detail}")
    return {"held_state": str(fresh[0].state)}


def _prove_dual_read(mixed: Any) -> dict[str, Any]:
    """Legacy tags still dispatch; tag-plus-block refuses without a bead."""
    _write_note(
        mixed,
        stem="sase-dualread",
        project_name=mixed.sase_name,
        lines=[
            "- [ ] #task Legacy plan errand #agent_plan\n",
            "- [ ] #task Legacy research errand #agent_research\n",
            _fenced_block(
                "- [ ] #task Combined tag and block errand #agent_plan\n", "#plan\n"
            ),
        ],
    )
    before = {str(r.bead_id) for r in mixed.requests() if r.bead_id}
    _settle(mixed, "dual read")
    modes = {r.mode for r in mixed.requests() if r.sase_block_digest is None}
    if "plan" not in modes or "research" not in modes:
        raise AssertionError(f"legacy tags did not dispatch: {sorted(modes)}")
    note_path = mixed.vault / "areas" / "sase-dualread.md"
    rows = _warning_rows(note_path)
    if not any("cannot be combined with" in row for row in rows):
        raise AssertionError(f"combined tag+block did not refuse: {rows}")
    after = {str(r.bead_id) for r in mixed.requests() if r.bead_id}
    if len(after - before) < 2:
        raise AssertionError("legacy tags drafted fewer than two beads")
    return {"legacy_modes": sorted(modes), "refusal_rows": len(rows)}


def run_sase_blocks_proofs(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], Any]:
    """Drive all six phase-4 proofs and return the report plus the world."""
    from e2e.privacy import collect_bob_request_blobs, scan_strict_blobs
    from e2e.real_sase_research import setup_research_sidecars
    from e2e.real_sase_sandbox import MixedSaseWorld

    mixed = MixedSaseWorld(world_root, bob_bin)
    mixed.setup_mixed(enforcement=True)
    setup_research_sidecars(mixed)
    blocks = _prove_blocks_dispatch(mixed)
    override = _prove_project_override(mixed)
    malformed = _prove_malformed(mixed)
    race = _prove_digest_race(mixed)
    cmdsub = _prove_cmdsub_gate(mixed)
    dual = _prove_dual_read(mixed)
    blobs = mixed.output_blobs()
    sentinel_hits = [
        str(hit)
        for hit in scan_strict_blobs(blobs)
        if "ZX9Q" in hit.marker or "zx9q" in hit.marker
    ]
    if sentinel_hits:
        raise AssertionError(f"sase-block run leaked markers: {sentinel_hits[:5]}")
    bob_calls = [c for c in mixed.bob_calls if isinstance(c, dict)]
    _, _, request_coverage = collect_bob_request_blobs(
        bob_calls, expected_requests={}, validate_response=None
    )
    report = {
        "driver_mode": "sase_blocks",
        "blocks_dispatch": blocks,
        "project_override": override,
        "malformed": malformed,
        "cmdsub_gate": cmdsub,
        "digest_race": race,
        "dual_read": dual,
        "bob_request_coverage": request_coverage,
        "submit_attempts": len(mixed.submit_attempts),
    }
    mixed.assert_paths_isolated()
    json.dumps(report, default=str)
    return report, mixed


__all__ = ["run_sase_blocks_proofs"]
