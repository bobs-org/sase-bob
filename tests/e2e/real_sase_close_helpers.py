"""Reusable enforced close/return helpers for source-SASE e2e proofs.

These helpers run inside the isolated driver process (source SASE loaded) and
operate on a :class:`RealSaseWorld`. They never touch the invoking pytest
process's stores: every checkout, artifact dir, and env mutation stays below
the driver's ``world`` root.

``finish_worker_bead`` is the reusable worker finish path: it records a bead
return and closes the bead through the real venv CLIs without any finalizer
declaration setup, so ordinary harvest tests and future phases can reuse it
without coupling to ``sase final`` artifacts.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

RETURN_SUMMARY = "Finished enforced worker proof"
RETURN_VERIFY = "Re-run the enforced close proof e2e"
RETURN_EVIDENCE = "abcdef1"


def pickup_worker_with_lifecycle(suite: Any, bead_id: str) -> dict[str, Any]:
    """Move an open drafted bead to ``in_progress`` via the store lifecycle API.

    Creates isolated worker checkout and artifact dirs below the world root so
    the worker's temporary state never touches the invoking SASE turn.
    """
    from sase.bead.cli_common import bead_store_mutation

    worker_checkout = suite.root / "worker-checkout"
    worker_artifacts = suite.root / "worker-artifacts"
    worker_checkout.mkdir(parents=True, exist_ok=True)
    worker_artifacts.mkdir(parents=True, exist_ok=True)
    for path in (worker_checkout, worker_artifacts):
        resolved = path.resolve()
        if not resolved.is_relative_to(suite.root.resolve()):
            raise AssertionError(f"worker path escaped the sandbox: {resolved}")

    checkout = Path(suite.project_root)
    with bead_store_mutation(
        cwd=checkout, no_push=True, mutation_origin="machine"
    ) as mutation:
        try:
            current = mutation.project.show(bead_id)
        except KeyError:
            raise AssertionError(
                f"worker bead missing from fixture store: {bead_id}"
            ) from None
        status = str(getattr(current.status, "value", current.status))
        if status != "in_progress":
            updated = mutation.project.update(bead_id, status="in_progress")
            updated_status = str(getattr(updated.status, "value", updated.status))
        else:
            updated_status = status
        if mutation.project.mutation_changed:
            mutation.commit(f"chore(beads): worker pickup {bead_id}")

    if updated_status != "in_progress":
        raise AssertionError(f"worker pickup left bead {bead_id} in {updated_status}")
    return {
        "bead_id": bead_id,
        "status": updated_status,
        "worker_checkout": str(worker_checkout.resolve()),
        "worker_artifacts": str(worker_artifacts.resolve()),
    }


def make_dirty_fixture_repo(suite: Any) -> dict[str, Any]:
    """Make the fixture project checkout dirty with synthetic content only."""
    project_root = Path(suite.project_root)
    readme = project_root / "README.md"
    previous = readme.read_text(encoding="utf-8") if readme.is_file() else ""
    readme.write_text(
        previous + "\nSynthetic worker dirt for close proofs.\n",
        encoding="utf-8",
    )
    app = project_root / "src" / "app.py"
    app.parent.mkdir(parents=True, exist_ok=True)
    app.write_text("print('synthetic worker dirt')\n", encoding="utf-8")
    return {
        "readme": str(readme.resolve()),
        "app": str(app.resolve()),
    }


def setup_finalizer_for_bead(
    suite: Any, bead_id: str, artifacts_dir: Path
) -> dict[str, Any]:
    """Persist the default plan and publish fixture context for one bead."""
    import os

    from sase.finalizers.plan import resolve_and_persist_finalizer_plan
    from sase.macro.directives import PromptDirectives

    artifacts_dir.mkdir(parents=True, exist_ok=True)
    nonce = "e2e-close-nonce-1"
    values = {
        "SASE_ARTIFACTS_DIR": str(artifacts_dir.resolve()),
        "SASE_AGENT_TIMESTAMP": "e2e-close-1",
        "SASE_AGENT_NAME": "e2e-close-agent",
        "SASE_FINAL_TURN_NONCE": nonce,
        "SASE_BEAD_ID": bead_id,
    }
    for key, value in values.items():
        os.environ[key] = value
        suite.env[key] = value

    resolve_and_persist_finalizer_plan(
        PromptDirectives(),
        artifacts_dir=str(artifacts_dir.resolve()),
    )
    proc = suite.cli("final", "context", "-f", "json", cwd=Path(suite.project_root))
    if proc.returncode != 0:
        raise AssertionError(
            "fixture final context failed: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"fixture final context is not JSON: {exc}") from exc
    template = payload.get("manifest_template")
    if not isinstance(template, dict):
        raise AssertionError("fixture final context has no manifest_template")
    return {
        "artifacts_dir": str(artifacts_dir.resolve()),
        "nonce": nonce,
        "context": payload,
        "template": template,
    }


def build_close_manifest(template: dict[str, Any]) -> dict[str, Any]:
    """Build a primary ``bead_action: close`` manifest from a template."""
    manifest = copy.deepcopy(template)
    try:
        repositories = manifest["payloads"][0]["payload"]["repositories"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AssertionError(f"manifest template has no repositories: {exc}") from exc
    if not isinstance(repositories, list) or not repositories:
        raise AssertionError("manifest template has no repositories")
    for repository in repositories:
        if not isinstance(repository, dict):
            raise AssertionError("manifest repository entry is not an object")
        repository["message"] = "fix(final): submit declaration"
        repository["bead_action"] = "close"
        repository.pop("bead_status", None)
    return manifest


def run_bead_close_refusal(suite: Any, bead_id: str) -> dict[str, Any]:
    """Run real ``sase bead close`` without a return; require exit 2 + remedy."""
    proc = suite.cli("bead", "close", bead_id, cwd=Path(suite.project_root))
    stderr = proc.stderr.strip()
    if proc.returncode != 2:
        raise AssertionError(
            f"sase bead close exited {proc.returncode}, want 2: {stderr}"
        )
    if f"sase bead return {bead_id}" not in stderr:
        raise AssertionError(
            f"close refusal omitted the return command for {bead_id}: {stderr}"
        )
    return {"returncode": proc.returncode, "stderr": stderr}


def run_final_submit_refusal(
    suite: Any, manifest: dict[str, Any], artifacts_dir: Path
) -> dict[str, Any]:
    """Submit a close manifest without a return; require a missing-return refusal."""
    from sase.finalizers.declaration import FINAL_SUBMISSION_FILENAME

    manifest_path = artifacts_dir / "close-manifest-refusal.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    proc = suite.cli(
        "final", "submit", str(manifest_path), cwd=Path(suite.project_root)
    )
    stderr = proc.stderr.strip()
    if proc.returncode == 0:
        raise AssertionError(
            f"sase final submit unexpectedly accepted a missing return: {proc.stdout}"
        )
    if "close_requires_return" not in stderr and "sase bead return" not in stderr:
        raise AssertionError(
            f"submit refusal omitted the missing-return diagnostic: {stderr}"
        )
    submission = artifacts_dir / FINAL_SUBMISSION_FILENAME
    if submission.is_file():
        raise AssertionError(
            "a refused close submit must not record an accepted declaration"
        )
    return {
        "returncode": proc.returncode,
        "stderr": stderr,
        "manifest_path": str(manifest_path.resolve()),
    }


def read_return_record(suite: Any, bead_id: str) -> dict[str, Any]:
    """Read back a bead's stored return through the bridge adapter."""
    record = suite.beads.bead(suite.project.key, bead_id)
    if record is None or record.return_record is None:
        raise AssertionError(f"bead {bead_id} has no stored return")
    return {
        "outcome": record.return_record.outcome,
        "summary": record.return_record.summary,
        "verify": record.return_record.verify,
        "evidence": list(record.return_record.evidence),
        "no_evidence": record.return_record.no_evidence,
    }


def finish_worker_bead(
    suite: Any,
    bead_id: str,
    *,
    summary: str = RETURN_SUMMARY,
    verify: str = RETURN_VERIFY,
    evidence: str = RETURN_EVIDENCE,
) -> dict[str, Any]:
    """Record a return and close a worker bead through the real venv CLIs.

    No finalizer declaration setup is required: this helper never reads or
    writes ``SASE_ARTIFACTS_DIR``. It returns the stored return and the final
    close facts for the report.
    """
    project_root = Path(suite.project_root)
    returned = suite.cli(
        "bead",
        "return",
        bead_id,
        "-o",
        "done",
        "-s",
        summary,
        "-v",
        verify,
        "-e",
        evidence,
        cwd=project_root,
        check=True,
    )
    if returned.returncode != 0:
        raise AssertionError(f"sase bead return failed: {returned.stderr.strip()}")
    stored = read_return_record(suite, bead_id)
    if stored["outcome"] != "done" or evidence not in stored["evidence"]:
        raise AssertionError(f"stored return mismatch for {bead_id}: {stored}")

    closed = suite.cli("bead", "close", bead_id, cwd=project_root, check=True)
    if closed.returncode != 0:
        raise AssertionError(f"sase bead close failed: {closed.stderr.strip()}")

    final = suite.beads.bead(suite.project.key, bead_id)
    if final is None or not final.is_closed:
        raise AssertionError(f"bead {bead_id} is not closed after finish")
    if not final.closed_done:
        raise AssertionError(f"bead {bead_id} did not close as done: {final}")
    if final.return_record is None or final.return_record.outcome != "done":
        raise AssertionError(f"close dropped the stored return for {bead_id}")
    return {
        "bead_id": bead_id,
        "status": final.status,
        "resolution": final.resolution,
        "return": {
            "outcome": final.return_record.outcome,
            "summary": final.return_record.summary,
            "verify": final.return_record.verify,
            "evidence": list(final.return_record.evidence),
        },
    }


def run_close_proofs(suite: Any) -> dict[str, Any]:
    """Draft enforced, refuse close/submit, return, submit, then close.

    Runs the full close-proof flow on one freshly drafted enforced bead and
    returns a JSON-safe report for the parent e2e test to assert. Every
    checkout, artifact dir, and env mutation stays below the driver world.
    """
    from sase.finalizers.declaration import FINAL_SUBMISSION_FILENAME

    gate = suite.fixture_report()
    bead_id = str(gate["bead_id"])
    project_key = str(gate["project_key"])

    request = suite.request()
    if not request.enforced:
        raise AssertionError("drafted generation is not stamped enforced")
    if str(request.bead_id) != bead_id:
        raise AssertionError("ledger bead does not match the drafted bead")

    cli_read = suite.cli(
        "bead",
        "read",
        bead_id,
        "-r",
        "Verify the enforced draft stamp",
        "--format",
        "json",
        cwd=Path(suite.project_root),
        check=True,
    )
    try:
        payload = json.loads(cli_read.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"bead read is not JSON: {exc}") from exc
    issue = payload.get("issue", payload) if isinstance(payload, dict) else {}
    if not isinstance(issue, dict) or not issue.get("close_requires_return"):
        raise AssertionError(
            f"enforced bead {bead_id} is not stamped close_requires_return"
        )

    pickup = pickup_worker_with_lifecycle(suite, bead_id)
    dirty = make_dirty_fixture_repo(suite)
    artifacts_dir = (Path(suite.root) / "finalizer-artifacts").resolve()
    if not artifacts_dir.is_relative_to(Path(suite.root).resolve()):
        raise AssertionError("finalizer artifacts escaped the sandbox")

    first = setup_finalizer_for_bead(suite, bead_id, artifacts_dir)
    manifest = build_close_manifest(first["template"])
    close_refusal = run_bead_close_refusal(suite, bead_id)
    submit_refusal = run_final_submit_refusal(suite, manifest, artifacts_dir)

    still_open = suite.beads.bead(project_key, bead_id)
    if still_open is None or still_open.is_closed:
        raise AssertionError(f"bead {bead_id} changed after refused close/submit")
    if str(still_open.status) != "in_progress":
        raise AssertionError(
            f"bead {bead_id} left {still_open.status} after refusals, want in_progress"
        )

    returned = suite.cli(
        "bead",
        "return",
        bead_id,
        "-o",
        "done",
        "-s",
        RETURN_SUMMARY,
        "-v",
        RETURN_VERIFY,
        "-e",
        RETURN_EVIDENCE,
        cwd=Path(suite.project_root),
        check=True,
    )
    if returned.returncode != 0:
        raise AssertionError(f"sase bead return failed: {returned.stderr.strip()}")
    stored_return = read_return_record(suite, bead_id)

    refreshed = setup_finalizer_for_bead(suite, bead_id, artifacts_dir)
    accepted_manifest = build_close_manifest(refreshed["template"])
    accepted_path = artifacts_dir / "close-manifest-accepted.json"
    accepted_path.write_text(
        json.dumps(accepted_manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    accepted = suite.cli(
        "final", "submit", str(accepted_path), cwd=Path(suite.project_root)
    )
    if accepted.returncode != 0:
        raise AssertionError(
            f"sase final submit refused an eligible return: {accepted.stderr.strip()}"
        )
    submission_file = artifacts_dir / FINAL_SUBMISSION_FILENAME
    if not submission_file.is_file():
        raise AssertionError("accepted close submit recorded no declaration")

    closed = suite.cli(
        "bead", "close", bead_id, cwd=Path(suite.project_root), check=True
    )
    if closed.returncode != 0:
        raise AssertionError(f"sase bead close failed: {closed.stderr.strip()}")
    final = suite.beads.bead(project_key, bead_id)
    if final is None or not final.is_closed or not final.closed_done:
        raise AssertionError(f"bead {bead_id} did not close as done")
    if final.return_record is None or final.return_record.outcome != "done":
        raise AssertionError(f"close dropped the stored return for {bead_id}")

    suite.assert_paths_isolated()
    for extra in (
        pickup["worker_checkout"],
        pickup["worker_artifacts"],
        str(artifacts_dir),
        dirty["readme"],
        dirty["app"],
    ):
        if not Path(extra).resolve().is_relative_to(Path(suite.root).resolve()):
            raise AssertionError(f"close proof path escaped the sandbox: {extra}")

    return {
        **gate,
        "enforced": True,
        "close_requires_return": True,
        "pickup": pickup,
        "dirty": dirty,
        "close_refusal": close_refusal,
        "submit_refusal": submit_refusal,
        "stored_return": stored_return,
        "submit_accepted": {
            "returncode": accepted.returncode,
            "submission": str(submission_file.resolve()),
        },
        "final_close": {
            "bead_id": final.id,
            "status": final.status,
            "resolution": final.resolution,
            "return_outcome": final.return_record.outcome
            if final.return_record
            else None,
        },
    }


__all__ = [
    "RETURN_EVIDENCE",
    "RETURN_SUMMARY",
    "RETURN_VERIFY",
    "build_close_manifest",
    "finish_worker_bead",
    "make_dirty_fixture_repo",
    "pickup_worker_with_lifecycle",
    "read_return_record",
    "run_bead_close_refusal",
    "run_close_proofs",
    "run_final_submit_refusal",
    "setup_finalizer_for_bead",
]
