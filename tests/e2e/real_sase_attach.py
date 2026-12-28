"""Stop the isolated driver between durable steps, then resume on disk."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Never
from unittest.mock import patch

from bob_sase import for_bead, sase_api
from bob_sase.ledger import Ledger, LedgerState
from e2e.real_sase_blocks import _settle, _tick
from e2e.real_sase_research import _install_extended_gh_responder, _sync_sase_beads
from e2e.real_sase_sandbox import SASE_KEY, MixedSaseWorld


def interrupt(w: MixedSaseWorld, target: str, step: str) -> Never:
    """Only the isolated child exits. No unwinding, finally blocks or clean shutdown."""
    check = for_bead.attach_refusal
    publish = sase_api._publish
    attach = sase_api.attach_in_store
    transition = Ledger.transition

    def stop() -> Never:
        assert not w.submit_attempts
        os._exit(86)

    def checked(*args: Any, **kwargs: Any) -> Any:
        refusal = check(*args, **kwargs)
        if step == "read" and refusal is None:
            stop()
        return refusal

    def published(directory: Path, bead: str) -> Any:
        if bead == target and step == "commit":
            stop()
        result = publish(directory, bead)
        if bead == target and step == "push" and result[0]:
            stop()
        return result

    def attached(*args: Any, **kwargs: Any) -> Any:
        refusal = attach(*args, **kwargs)
        if step == "recheck" and refusal is None:
            stop()
        return refusal

    def transitioned(*args: Any, **kwargs: Any) -> Any:
        if (step, kwargs.get("to")) in {
            ("draft", LedgerState.DRAFTED),
            ("bind", LedgerState.CLAIMED),
        }:
            stop()
        request = transition(*args, **kwargs)
        if step == "claim" and kwargs.get("to") == LedgerState.CLAIMED:
            stop()
        return request

    with (
        patch.object(for_bead, "attach_refusal", checked),
        patch.object(sase_api, "_publish", published),
        patch.object(sase_api, "attach_in_store", attached),
        patch.object(Ledger, "transition", transitioned),
    ):
        _settle(w, step)
    raise AssertionError(f"did not reach {step}: {w.requests()}")


def resume(root: Path, bob_bin: Path) -> tuple[MixedSaseWorld, str]:
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    w = MixedSaseWorld(root, bob_bin)
    w.reopen_mixed()
    _install_extended_gh_responder(w)
    w.beads = sase_api.SaseBeads()
    w.cancels = sase_api.SaseBeadCancels()
    w.advance(122)
    assert not w.submit_attempts
    if notes := w.agent_notes():
        # If Bob already bound the task, the remote must already protect it.
        # Check before the first recovery tick can repair a missing dependency.
        (note,) = notes
        _sync_sase_beads(w, "pull")
        with open_bead_project_for_beads_dir(w.sase_beads_dir) as store:
            bound = sase_api.BeadRecord.of(store.show(note.stem))
            assert bound.works_on and not bound.is_closed
            bug = sase_api.BeadRecord.of(store.show(bound.works_on.bead_id))
            assert bug.dependencies == (bound.id,)
    _tick(w, "recover")
    _tick(w, "repeat")
    (request,) = w.requests()
    runs = w.beads.draft(SASE_KEY, request.external_ref, None).matches
    (run,) = runs
    assert run.works_on and run.id == request.bead_id
    assert [note.stem for note in w.agent_notes()] == [run.id]
    return w, run.works_on.bead_id


def compete(w: MixedSaseWorld, target: str) -> str:
    """Let the younger run publish between the older one's commit and push."""
    import json
    import shutil
    import sys

    from e2e.real_sase_support import run_real_sase_case

    # The conflict handler runs git rebase --continue with GIT_EDITOR=true.
    editor = shutil.which("true", path="/usr/bin:/bin")
    assert editor
    (w.root / "tools-bin" / "true").symlink_to(editor)
    winner = None
    failure = None
    publish = sase_api._publish

    def interleave(directory: Path, bead: str) -> Any:
        nonlocal winner, failure
        if bead == target and winner is None:
            proc = run_real_sase_case(
                w.root / "apollo" / "world",
                bob_bin=w.bob_bin,
                runtime={
                    "python": Path(sys.executable),
                    "sase_source": Path(os.environ["SASE_PYTHON_PATH"]),
                    "core_source": Path(os.environ["SASE_RUST_CORE_PATH"]),
                    "bob_source": Path(__file__).resolve().parents[2],
                },
                mode="works_on",
                extra_env={"E2E_WORKS_ON": "apollo"},
            )
            if proc.returncode:
                # The bridge catches exceptions from a push and defers the request.
                failure = proc.stderr or proc.stdout
                raise AssertionError(failure)
            winner = json.loads(proc.stdout)["run"]
        return publish(directory, bead)

    with patch.object(sase_api, "_publish", interleave):
        _settle(w, "older run")
    assert winner, failure or w.requests()
    return winner


def apollo(root: Path, bob_bin: Path) -> tuple[MixedSaseWorld, str]:
    """A second host with its own config, home, vault, ledger and machine clone."""
    from sase.bead.store_locator import open_bead_project_for_beads_dir
    from sase.config.core import clear_config_cache

    from e2e.real_sase_research import setup_research_sidecars

    w = MixedSaseWorld(root, bob_bin)
    w.setup_mixed()
    shared = root.parents[1] / "sidecar-bares" / SASE_KEY / "beads.git"
    setup_research_sidecars(w, shared_sase_beads=shared)
    w.set_machines("athena", "apollo")
    w.set_host("apollo")
    (w.sase_home / "machine_name").write_text("apollo\n")
    config = w.home / ".config" / "sase"
    (config / "sase_athena.yml").unlink()
    (config / "sase_apollo.yml").write_text(
        "id:\n  username: e2e\n  machine_name: apollo\n"
    )
    clear_config_cache()
    w.cancels = sase_api.SaseBeadCancels()
    with open_bead_project_for_beads_dir(w.sase_beads_dir) as store:
        (bug,) = [b for b in store.list_issues() if b.task_type == "bug"]
    return w, bug.id
