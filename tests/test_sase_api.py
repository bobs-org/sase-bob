"""The sase adapter: bead drafting against the installed sase.

Every ``contract`` test here runs the real sase on a throwaway bead store in
a temp git repo (``HOME`` and git identity point into the temp dir), so a
sase change that moves one of these calls fails here and nowhere else.
"""

from __future__ import annotations

import inspect
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bob_sase import sase_api
from bob_sase.draft import VAULT_INSTRUCTIONS, WorkerSnapshot, bead_description
from bob_sase.ledger import request_digest
from bob_sase.returns import FENCE_INFO
from bob_sase.sase_api import (
    CREATION_REASON,
    DRAFT_WORKFLOW,
    BeadDraft,
    DraftResult,
    FieldProblemError,
    SaseApiError,
    SaseBeads,
    draft_bead,
    draft_in_store,
)
from bob_sase.task_types import bob_task_fields

DIGEST = request_digest("00000000-0000-4000-8000-000000000001")
REF = f"bob:req:{DIGEST}"
SASE_BIN = Path(sys.executable).parent / "sase"


def _draft(title: str = "Water the plants", **changes: Any) -> BeadDraft:
    snapshot = WorkerSnapshot(title, ("every Monday", "the ferns too"))
    values: dict[str, Any] = {
        "title": title,
        "description": bead_description(snapshot),
        "external_ref": REF,
        "fields": bob_task_fields(request_digest=DIGEST, generation=1),
    }
    values.update(changes)
    return BeadDraft(**values)


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A git repo with an initialized bead store, isolated from the real home.

    sase's pytest guard only lets a bead store be created under the sandbox
    dir (``SASE_PYTEST_SANDBOX_DIR``, set by ``conftest.py``).
    """
    import tempfile

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "sase-bob tests")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "tests@example.invalid")
    sandbox = Path(os.environ["SASE_PYTEST_SANDBOX_DIR"])
    repo = Path(tempfile.mkdtemp(prefix="project-", dir=sandbox))
    _run(["git", "init", "-q"], repo)
    _run(["git", "commit", "-q", "--allow-empty", "-m", "init"], repo)
    _run([str(SASE_BIN), "bead", "init"], repo)
    return repo


def _run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        argv,
        cwd=cwd,
        capture_output=True,
        text=True,
        env=dict(os.environ),
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    return proc


def _beads_dir(store: Path) -> Path:
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        return Path(mutation.project.beads_dir)


@contextmanager
def _opener_for(store: Path) -> Iterator[Any]:
    calls: list[str] = []

    @contextmanager
    def opener(project: str) -> Iterator[tuple[Path, Path, Any]]:
        calls.append(project)
        yield store, _beads_dir(store), None

    yield opener, calls


# --------------------------------------------------------------------------- #
# Contracts with the installed sase
# --------------------------------------------------------------------------- #


@pytest.mark.contract
def test_a_draft_creates_one_open_bob_bead_then_dedupes(store: Path) -> None:
    first = draft_in_store(store, REF, _draft())
    assert first.matches == () and first.published is True
    created = first.created
    assert created is not None
    assert created.task_type == "bob" and created.status == "open"
    assert created.external_ref == REF
    assert dict(created.fields) == {
        "request_digest": DIGEST,
        "mode": "direct",
        "generation": "1",
    }
    again = draft_in_store(store, REF, _draft("A different title"))
    assert again.created is None
    assert [m.id for m in again.matches] == [created.id]
    lookup = draft_in_store(store, REF, None)
    assert [m.id for m in lookup.matches] == [created.id]
    assert draft_in_store(store, "bob:req:000000000000", None) == DraftResult()

    from sase.bead.store_locator import open_bead_project_for_beads_dir

    with open_bead_project_for_beads_dir(_beads_dir(store)) as project:
        (issue,) = project.list_issues()
    assert issue.title == "Water the plants"
    assert getattr(issue.size, "value", issue.size) == "medium"
    assert issue.creation_reason == CREATION_REASON
    assert issue.is_ready_to_work is False


@pytest.mark.contract
def test_a_closed_bead_with_the_ref_still_matches(store: Path) -> None:
    from sase.bead.cli_common import bead_store_mutation
    from sase.bead.model import Resolution

    created = draft_in_store(store, REF, _draft()).created
    assert created is not None
    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        mutation.project.close([created.id], resolution=Resolution.CANCELED)
        mutation.commit("close")
    found = draft_in_store(store, REF, _draft())
    assert found.created is None
    (match,) = found.matches
    assert match.id == created.id and match.is_closed


@pytest.mark.contract
def test_sase_bead_read_shows_the_snapshot_and_the_return_contract(
    store: Path,
) -> None:
    created = draft_in_store(store, REF, _draft()).created
    assert created is not None
    proc = _run(
        [str(SASE_BIN), "bead", "read", created.id, "-r", "contract test"], store
    )
    text = " ".join(proc.stdout.split())
    assert "Water the plants" in text
    assert "- every Monday" in text and "- the ferns too" in text
    assert " ".join(VAULT_INSTRUCTIONS.split()) in text
    assert f"```{FENCE_INFO}" in text
    for key in ("outcome:", "summary:", "verify:", "evidence:", "no_evidence:"):
        assert key in text
    assert re.search(r"Ref: bob:req:[0-9a-f]{12}", text)


@pytest.mark.contract
def test_draft_bead_writes_through_its_store_and_hints_convergence(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.bead.background_store as background_store

    hinted: list[str] = []
    monkeypatch.setattr(
        background_store, "schedule_beads_sidecar_convergence", hinted.append
    )
    with _opener_for(store) as (opener, calls):
        made = draft_bead("gh_o__p", REF, _draft(), open_store=opener)
        assert made.created is not None and hinted == ["gh_o__p"]
        found = draft_bead("gh_o__p", REF, None, open_store=opener)
    assert [m.id for m in found.matches] == [made.created.id]
    assert calls == ["gh_o__p", "gh_o__p"]
    assert hinted == ["gh_o__p"]  # a lookup hints nothing


@pytest.mark.contract
def test_a_relocated_bead_comes_back_under_its_published_id(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.bead.relocation as relocation

    monkeypatch.setattr(
        relocation, "resolve_created_bead_id", lambda bead_id, moves: "p-99"
    )
    made = draft_in_store(store, REF, _draft())
    assert made.created is not None and made.created.id == "p-99"


@pytest.mark.contract
def test_a_store_that_is_not_the_leased_one_refuses(store: Path) -> None:
    with pytest.raises(SaseApiError) as excinfo:
        draft_in_store(store, REF, _draft(), beads_dir=store / "elsewhere")
    assert excinfo.value.code == "bead_store:refused"


@pytest.mark.contract
def test_bad_fields_refuse_before_any_store_opens(store: Path) -> None:
    bad = _draft(fields={"request_digest": "XYZ", "mode": "plan", "generation": "x"})
    with (
        _opener_for(store) as (opener, calls),
        pytest.raises(FieldProblemError) as excinfo,
    ):
        draft_bead("gh_o__p", REF, bad, open_store=opener)
    assert excinfo.value.fields == ("request_digest", "mode", "generation")
    assert calls == []


@pytest.mark.contract
def test_machine_store_leases_a_machine_store_and_refreshes_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sase.bead.background_store as background_store
    import sase.bead.sync as sync

    real = inspect.signature(background_store.writable_bead_store_for_machine)
    for name in ("workflow", "holder"):
        assert real.parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
    refresh = inspect.signature(sync.refresh_bead_store)
    assert next(iter(refresh.parameters)) == "beads_dir"
    assert list(inspect.signature(sync.publish_bead_claim).parameters) == [
        "beads_dir",
        "bead_id",
        "agent_name",
    ]
    assert (
        "project"
        in inspect.signature(
            background_store.schedule_beads_sidecar_convergence
        ).parameters
    )

    seen: dict[str, Any] = {}

    @contextmanager
    def lease(project: str, **kwargs: Any) -> Iterator[Any]:
        seen.update(project=project, **kwargs)
        context = SimpleNamespace(checkout_dir=tmp_path / "ws")
        yield SimpleNamespace(beads_dir=tmp_path / "ws" / "beads", context=context)

    def refresh(beads_dir: Path) -> None:
        raise RuntimeError("offline")

    monkeypatch.setattr(background_store, "writable_bead_store_for_machine", lease)
    monkeypatch.setattr(sync, "refresh_bead_store", refresh)
    with sase_api.machine_store("gh_o__p") as (checkout, beads_dir, context):
        assert checkout == tmp_path / "ws"
        assert beads_dir == tmp_path / "ws" / "beads"
        assert context.checkout_dir == checkout
    assert seen == {
        "project": "gh_o__p",
        "workflow": DRAFT_WORKFLOW,
        "holder": "bob-dispatch:gh_o__p",
    }


@pytest.mark.contract
def test_a_failing_validator_is_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    import sase.task_types.fields as fields

    def broken(*args: Any) -> Any:
        raise RuntimeError("validator moved")

    monkeypatch.setattr(fields, "task_type_field_problems", broken)
    with pytest.raises(SaseApiError) as excinfo:
        draft_bead("gh_o__p", REF, _draft())
    assert excinfo.value.code == "bead_fields:RuntimeError"


# --------------------------------------------------------------------------- #
# Without a store
# --------------------------------------------------------------------------- #


def test_a_store_failure_is_wrapped_without_its_message() -> None:
    @contextmanager
    def broken(project: str) -> Iterator[Any]:
        raise RuntimeError("Water the plants: secret title")
        yield  # pragma: no cover

    with pytest.raises(SaseApiError) as excinfo:
        draft_bead("gh_o__p", REF, None, open_store=broken)
    assert excinfo.value.code == "bead_draft:RuntimeError"
    assert "secret" not in str(excinfo.value)


def test_the_draft_must_carry_the_ref_it_is_looked_up_by() -> None:
    with pytest.raises(ValueError, match="external_ref"):
        draft_bead("gh_o__p", "bob:req:000000000000", _draft())


def test_tests_never_lease_a_real_store() -> None:
    with pytest.raises(SaseApiError) as excinfo:
        SaseBeads().draft("gh_o__p", REF, None)
    assert excinfo.value.code == "bead_draft:AssertionError"
