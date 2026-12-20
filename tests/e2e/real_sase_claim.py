"""Source-SASE and real-Bob coverage for direct claim delivery."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from e2e.real_sase_close_helpers import build_close_manifest
from e2e.real_sase_completion import upsert_agent_index_row
from e2e.real_sase_plans import (
    _materialize_turn,
    _note_snapshot,
    _sase_project_file,
    _sync_sase_beads,
)
from e2e.real_sase_research import _research_trips, setup_research_sidecars
from e2e.real_sase_sandbox import SASE_KEY, MixedSaseWorld


def _state(value: object) -> str:
    return str(getattr(value, "value", value))


def run_claim_driver(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Claim a real task, return it without ``SASE_BEAD_ID``, then harvest Review."""
    import uuid

    from sase.core.agent_artifact_paths import canonical_agent_artifact_path
    from sase.core.process_identity import process_identity_token
    from sase.finalizers.plan import resolve_and_persist_finalizer_plan
    from sase.macro.directives import PromptDirectives

    mixed = MixedSaseWorld(world_root, bob_bin)
    mixed.setup_mixed(enforcement=True)
    # The real claim CLI drafts through a machine operational workspace lease,
    # which needs a writable clone of the project's beads sidecar. Primary-only
    # stores leave that lease with no writable bead store, so provision the
    # same disposable sidecars the other real SASE suites use.
    setup_research_sidecars(mixed)
    assert mixed.vault is not None and mixed.sase_root is not None

    task_note = mixed.vault / "areas" / "claim-e2e.md"
    task_note.parent.mkdir(parents=True, exist_ok=True)
    task_note.write_text(
        "---\n"
        'type: "[[project]]"\n'
        f"sase_project: {mixed.sase_name}\n"
        "---\n\n"
        f"# {mixed.sase_name}\n\n"
        "- [ ] #task Verify direct Bob claim completion #agent\n",
        encoding="utf-8",
    )
    tasks = mixed.bob().requests().requests
    if len(tasks) != 1 or not tasks[0].eligible:
        raise AssertionError(f"expected one eligible Bob task, got {tasks!r}")

    agent_name = "claim-worker"
    timestamp = "20261219170000"
    artifacts = Path(
        canonical_agent_artifact_path(SASE_KEY, "ace-run", timestamp)
    ).resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    identity = process_identity_token(pid)
    meta: dict[str, Any] = {
        "name": agent_name,
        "model": "codex/gpt-6",
        "source_machine": "athena",
        "hostname": "athena",
        "started_at": "2026-12-19T17:00:00+00:00",
        "project_file": str(_sase_project_file(mixed)),
        "workspace_dir": str(mixed.sase_root),
        "pid": pid,
        "process_identity": identity,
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
    upsert_agent_index_row(artifacts, context="claim e2e running worker index")

    # A launched worker carries its run timestamp; the finalizer's turn
    # identity (``sase final context`` / ``submit``) requires it.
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

    claim_proc = mixed.cli(
        "bob", "claim", tasks[0].locator, "-f", "json", cwd=mixed.sase_root
    )
    if claim_proc.returncode != 0:
        raise AssertionError(
            f"sase bob claim failed: {claim_proc.stderr or claim_proc.stdout}"
        )
    claim = json.loads(claim_proc.stdout)
    bead_id = str(claim.get("bead_id") or "")
    if claim.get("status") != "attached" or not bead_id:
        raise AssertionError(f"unexpected claim result: {claim}")

    meta_after_claim = json.loads((artifacts / "agent_meta.json").read_text())
    if meta_after_claim.get("bead_id") != bead_id:
        raise AssertionError(
            f"claim did not bind agent_meta bead_id: {meta_after_claim}"
        )
    if "SASE_BEAD_ID" in mixed.env or "SASE_BEAD_ID" in os.environ:
        raise AssertionError("claim e2e inherited SASE_BEAD_ID")
    _sync_sase_beads(mixed, "pull")
    bead_after_claim = mixed.beads.bead(SASE_KEY, bead_id)
    if bead_after_claim is None:
        raise AssertionError(f"real Bob claim did not draft bead {bead_id}")
    agent_after_claim = mixed.bob().show_agent(bead_id)

    # ``sase bead return`` evidence must be a commit SHA, a SASE reference, or
    # an https URL: cite the fixture checkout's real HEAD commit.
    evidence = mixed._run(
        ["git", "rev-parse", "HEAD"], cwd=mixed.sase_root
    ).stdout.strip()
    returned = mixed.cli(
        "bead",
        "return",
        bead_id,
        "-o",
        "done",
        "-s",
        "Completed direct claim e2e",
        "-v",
        "Run the real claim and Review test",
        "-e",
        evidence,
        cwd=mixed.sase_root,
    )
    if returned.returncode != 0:
        raise AssertionError(
            f"sase bead return failed without SASE_BEAD_ID: "
            f"{returned.stderr or returned.stdout}"
        )
    _sync_sase_beads(mixed, "pull")
    stored = mixed.beads.bead(SASE_KEY, bead_id)
    if stored is None or stored.return_record is None:
        raise AssertionError("sase bead return did not persist on the real bead")

    artifacts.mkdir(parents=True, exist_ok=True)
    resolve_and_persist_finalizer_plan(PromptDirectives(), artifacts_dir=str(artifacts))
    nonce = f"claim-final-{uuid.uuid4().hex}"
    mixed.env["SASE_FINAL_TURN_NONCE"] = nonce
    os.environ["SASE_FINAL_TURN_NONCE"] = nonce
    (mixed.sase_root / "README.md").write_text(
        "Synthetic direct claim finalizer change.\n", encoding="utf-8"
    )
    generated = mixed.sase_root / "src" / "claim_e2e.py"
    generated.parent.mkdir(parents=True, exist_ok=True)
    generated.write_text("CLAIM_E2E = True\n", encoding="utf-8")

    context_proc = mixed.cli("final", "context", "-f", "json", cwd=mixed.sase_root)
    if context_proc.returncode != 0:
        raise AssertionError(
            f"sase final context failed: {context_proc.stderr or context_proc.stdout}"
        )
    context = json.loads(context_proc.stdout)
    template = context.get("manifest_template")
    if not isinstance(template, dict) or bead_id not in json.dumps(context):
        raise AssertionError(
            f"final context did not resolve bead_id from agent_meta: {context}"
        )
    manifest = build_close_manifest(template)
    manifest_path = artifacts / "claim-close-manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    final_submit = mixed.cli("final", "submit", str(manifest_path), cwd=mixed.sase_root)
    if final_submit.returncode != 0:
        raise AssertionError(
            f"sase final submit failed: {final_submit.stderr or final_submit.stdout}"
        )
    closed = mixed.cli("bead", "close", bead_id, cwd=mixed.sase_root)
    if closed.returncode != 0:
        raise AssertionError(f"bead close failed: {closed.stderr or closed.stdout}")
    _sync_sase_beads(mixed, "pull")
    bead_after_close = mixed.beads.bead(SASE_KEY, bead_id)
    if bead_after_close is None or not bead_after_close.is_closed:
        raise AssertionError(f"finalizer did not close {bead_id}")

    settled = _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=agent_name,
        timestamp=timestamp,
        state="settled",
        extra_meta={
            "bead_id": bead_id,
            "pid": pid,
            "process_identity": identity,
        },
        model="codex/gpt-6",
    )
    if settled["verdict"] != "settled":
        raise AssertionError(f"expected settled host completion, got {settled}")

    tick = mixed.tick()
    if tick.errors:
        raise AssertionError(f"Review harvest failed: {tick.errors}")
    requests = mixed.requests()
    if len(requests) != 1:
        raise AssertionError(f"expected one direct claim ledger request: {requests}")
    request = requests[0]
    note = _note_snapshot(mixed, bead_id)
    report = {
        "claim": claim,
        "bead_id": bead_id,
        "meta_bead_id": meta_after_claim.get("bead_id"),
        "bead_after_claim": {
            "status": _state(bead_after_claim.status),
            "assignee": bead_after_claim.assignee,
        },
        "agent_after_claim": {"state": agent_after_claim.state},
        "return_evidence": evidence,
        "return": {
            "outcome": stored.return_record.outcome,
            "summary": stored.return_record.summary,
            "verify": stored.return_record.verify,
            "evidence": list(stored.return_record.evidence),
        },
        "final_context_bead_id": bead_id if bead_id in json.dumps(context) else None,
        "finalizer_submit_returncode": final_submit.returncode,
        "bead_after_close": {
            "status": _state(bead_after_close.status),
            "resolution": bead_after_close.resolution,
        },
        "ledger_after_harvest": {
            "state": _state(request.state),
            "note_state": request.note_state,
        },
        "review_note": {
            "state": note["state"],
            "origin": "dispatch" if "origin: dispatch" in note["body"] else None,
            "outcome": note["outcome"],
            "evidence": note["evidence"],
        },
        "pending_launch_gates": [],
        "submit_attempts": list(mixed.submit_attempts),
        "trips": _research_trips(mixed),
        "artifacts_dir": str(artifacts),
    }
    mixed.assert_paths_isolated()
    return report, mixed


__all__ = ["run_claim_driver"]
