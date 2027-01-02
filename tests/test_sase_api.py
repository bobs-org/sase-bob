"""The sase adapter: bead drafting against the installed sase.

Every ``contract`` test here runs the real sase on a throwaway bead store in
a temp git repo (``HOME`` and git identity point into the temp dir), so a
sase change that moves one of these calls fails here and nowhere else.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bob_sase import sase_api
from bob_sase.answer import answer_bead
from bob_sase.asks import DONE_NOTE, UPDATE_CLOSING, UPDATE_LEAD
from bob_sase.cancel import CANCELING
from bob_sase.config import parse_config
from bob_sase.draft import VAULT_INSTRUCTIONS, bead_description
from bob_sase.launch_gate import (
    DROP_CLOSE_REASON,
    GateMember,
    command_body,
    gate_spec,
)
from bob_sase.ledger import LedgerState, Request, request_digest
from bob_sase.linked_section import late_note
from bob_sase.mirror import MirrorRender
from bob_sase.returns import FENCE_INFO
from bob_sase.sase_api import (
    CREATION_REASON,
    DRAFT_WORKFLOW,
    LINK_REASON_CHARS,
    NEXT_RUN_REASON,
    NOTIFY_SENDER,
    BeadDraft,
    BeadDraftLink,
    BeadRecord,
    DraftResult,
    FieldProblemError,
    LateLinks,
    LateResult,
    LaunchAck,
    SaseAgents,
    SaseApiError,
    SaseBeadCancels,
    SaseBeads,
    SaseGates,
    SaseLauncher,
    SaseNotifier,
    TaskUpdate,
    TaskUpdated,
    WorksOn,
    add_late_links_in_store,
    bead_in_store,
    close_in_store,
    draft_bead,
    draft_in_store,
    issue_tree_in_store,
    ready_in_store,
    validate_gate_spec,
)
from bob_sase.sase_api import task_type_sections_available as section_probe
from bob_sase.sase_client import SaseClient
from bob_sase.task_types import bob_task_fields
from bob_sase.tick import CANCELS
from fakes.fake_vault import tagged
from fakes.linked_world import LinkWorld
from fakes.tick_world import World

DIGEST = request_digest("00000000-0000-4000-8000-000000000001")
REF = f"bob:req:{DIGEST}"
SASE_BIN = Path(sys.executable).parent / "sase"


def _draft(title: str = "Water the plants", **changes: Any) -> BeadDraft:
    snapshot = MirrorRender(
        f"{title}\n\nRequirements:\n1. [ ] every Monday\n2. [ ] the ferns too"
    )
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


def _sase_task(store: Path, title: str, *, context: Any = None) -> str:
    """An ordinary task bead, which the bridge itself never makes."""
    from sase.bead.cli_common import bead_store_mutation
    from sase.bead.model import IssueType

    with bead_store_mutation(
        cwd=store, no_push=True, operation_context=context
    ) as mutation:
        issue = mutation.project.create(
            title=title, issue_type=IssueType.TASK, task_type="bug", size="small"
        )
        mutation.commit(f"create {issue.id}")
    return str(issue.id)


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
def test_sase_api_exposes_task_image_helpers() -> None:
    assert callable(sase_api.prepare_task_image_import)
    assert callable(sase_api.prepare_agent_task_image_import)
    assert callable(sase_api.upload_prepared_task_image)
    assert callable(sase_api.confirm_prepared_task_image)
    assert callable(sase_api.task_image_source_provenance)
    assert sase_api.agent_task_image_import_available() is True
    assert sase_api.task_attachment_import_available() is True
    assert sase_api.agent_task_attachment_import_available() is True
    errors = sase_api.task_image_errors()
    assert errors.validation is not errors.store
    assert errors.policy is not errors.upload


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
def test_a_draft_stores_its_model_and_a_retry_keeps_the_first_one(
    store: Path,
) -> None:
    created = draft_in_store(store, REF, _draft(model="@large")).created
    assert created is not None and created.model == "@large"
    retry = draft_in_store(store, REF, _draft(model="@xlarge"))
    assert retry.created is None
    assert [(m.id, m.model) for m in retry.matches] == [(created.id, "@large")]

    from sase.bead.store_locator import open_bead_project_for_beads_dir

    with open_bead_project_for_beads_dir(_beads_dir(store)) as project:
        (issue,) = project.list_issues()
    assert (issue.id, issue.model) == (created.id, "@large")


@pytest.mark.contract
def test_a_draft_without_a_model_stores_none(store: Path) -> None:
    created = draft_in_store(store, REF, _draft()).created
    assert created is not None
    found = bead_in_store(store, created.id)
    assert found is not None and found.model == ""


@pytest.mark.contract
def test_a_draft_with_attachments_creates_one_note_with_manifest(
    store: Path,
) -> None:
    """The store phase writes the frozen note and manifest in one create."""
    import hashlib

    payload = b"\x89PNG\r\n\x1a\n" + b"\x07" * 32
    digest = hashlib.sha256(payload).hexdigest()
    wire = {
        "name": "image-1.png",
        "sha256": digest,
        "size_bytes": len(payload),
        "mime_type": "image/png",
        "image": {"width": 8, "height": 6},
        "visibility": "private",
    }
    note = "Images mirrored from the Bob task.\n\n@attachment:image-1.png"
    made = draft_in_store(store, REF, _draft(initial_note=note, attachments=(wire,)))
    assert made.matches == ()
    created = made.created
    assert created is not None
    assert created.initial_note == note
    assert [item.name for item in created.attachments] == ["image-1.png"]
    assert created.attachments[0].sha256 == digest
    assert created.attachments[0].visibility == "private"

    from bob_sase.sase_api import draft_manifest_matches

    again = draft_in_store(store, REF, _draft(initial_note=note, attachments=(wire,)))
    assert again.created is None
    assert [m.id for m in again.matches] == [created.id]
    assert draft_manifest_matches(
        _draft(initial_note=note, attachments=(wire,)), again.matches[0]
    )
    changed = dict(wire, sha256="b" * 64)
    assert not draft_manifest_matches(
        _draft(initial_note=note, attachments=(changed,)), again.matches[0]
    )


@pytest.mark.contract
def test_issue_tree_returns_text_free_hierarchy_facts(store: Path) -> None:
    made = draft_in_store(store, REF, _draft()).created
    assert made is not None
    (row,) = issue_tree_in_store(store)
    created_at = datetime.fromisoformat(row.pop("created_at"))
    assert created_at.utcoffset() == timedelta(0)
    assert row == {
        "id": made.id,
        "issue_type": "task",
        "parent_id": None,
        "status": "open",
        "resolution": None,
    }


@pytest.mark.contract
def test_a_redo_draft_repairs_an_interrupted_canonical_lineage_link(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Rust-backed store accepts the bridge's canonical derived link."""
    from sase.bead.cli_common import bead_store_mutation
    from sase.bead.project import BeadProject

    prior = draft_in_store(store, REF, _draft()).created
    assert prior is not None
    redo_digest = request_digest("00000000-0000-4000-8000-000000000002")
    redo_ref = f"bob:req:{redo_digest}"
    redo = _draft(
        "Redo the plants",
        external_ref=redo_ref,
        fields=bob_task_fields(request_digest=redo_digest, generation=2),
        derives_from=prior.id,
    )

    real_add_link = BeadProject.add_link

    def interrupt_before_link(
        project: Any,
        issue_id: str,
        target_ref: str,
        relation: str,
        description: str,
        *,
        origin: str = "manual",
    ) -> Any:
        if relation == "derives-from":
            raise RuntimeError("simulated interruption before lineage write")
        return real_add_link(
            project,
            issue_id,
            target_ref,
            relation,
            description,
            origin=origin,
        )

    with monkeypatch.context() as fault:
        fault.setattr(BeadProject, "add_link", interrupt_before_link)
        with pytest.raises(
            RuntimeError, match="simulated interruption before lineage write"
        ):
            draft_in_store(store, redo_ref, redo)

    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        matches = [
            issue
            for issue in mutation.project.list_issues()
            if issue.external_ref == redo_ref
        ]
    assert len(matches) == 1
    orphan = matches[0]
    assert not any(link.relation == "derives-from" for link in orphan.links)

    recovered = draft_in_store(store, redo_ref, redo)
    assert recovered.created is None and recovered.published is True
    assert recovered.repaired is True
    assert [match.id for match in recovered.matches] == [orphan.id]
    retried = draft_in_store(store, redo_ref, redo)
    assert retried.created is None
    assert retried.repaired is False
    assert [match.id for match in retried.matches] == [orphan.id]

    # Reopen the actual store after publication: the edge must be durable and
    # owned by N+1, with the canonical target and the supported provenance.
    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        persisted = mutation.project.show(orphan.id)
    links = [link for link in persisted.links if link.relation == "derives-from"]
    assert len(links) == 1
    assert links[0].target_ref == f"bead:{prior.id}"
    assert links[0].direction == "out"
    assert links[0].origin == "derived"
    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        assert len(mutation.project.list_issues()) == 2


@pytest.mark.contract
@pytest.mark.parametrize(
    "stored",
    ["before the upgrade", "before a vault edit", "before it became a question"],
)
def test_a_redo_is_repaired_whatever_its_stored_prose_says(
    store: Path, stored: str
) -> None:
    """Only the bridge's own facts identify the generation to repair."""
    prior = draft_in_store(store, REF, _draft()).created
    assert prior is not None
    digest = request_digest("00000000-0000-4000-8000-000000000004")
    ref = f"bob:req:{digest}"
    facts = bob_task_fields(request_digest=digest, generation=2)
    old = (
        facts
        if stored == "before the upgrade"
        else {**facts, "bob_task": "Old text", "requested_changes": "again"}
    )
    # Drafted without lineage: what a crash before the link write leaves.
    orphan = draft_in_store(
        store, ref, _draft("Redo", external_ref=ref, fields=old)
    ).created
    assert orphan is not None

    new = {**facts, "bob_task": "New text", "requested_changes": "again"}
    new["agent_instructions"] = "From dev:\n- Added since"
    new["linked_tasks"] = "1 linked task could not be read."
    if stored == "before it became a question":
        new["question"] = "true"
    redo = _draft("Redo", external_ref=ref, fields=new, derives_from=prior.id)
    wrong = {**new, "generation": "3"}
    refused = draft_in_store(
        store,
        ref,
        _draft("Redo", external_ref=ref, fields=wrong, derives_from=prior.id),
    )
    assert refused.repaired is False

    recovered = draft_in_store(store, ref, redo)
    assert recovered.repaired is True and recovered.created is None
    # The repair adds the link; it never rewrites the stored text.
    assert [dict(match.fields) for match in recovered.matches] == [old]


def _drafted(
    store: Path, n: int, links: tuple[BeadDraftLink, ...] = (), **changes: Any
) -> str:
    """Draft the bead of synthetic request ``n`` and return its ID."""
    digest = request_digest(f"00000000-0000-4000-8000-{n:012d}")
    values: dict[str, Any] = {
        "external_ref": f"bob:req:{digest}",
        "fields": bob_task_fields(request_digest=digest, generation=1),
        "links": links,
    }
    draft = _draft(f"Task {n}", **(values | changes))
    created = draft_in_store(store, draft.external_ref, draft).created
    assert created is not None
    return created.id


def _links_of(store: Path, bead_id: str) -> list[tuple[str, str, str, str]]:
    """``(relation, target, reason, origin)`` for each link the bead itself stores."""
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        links = mutation.project.show(bead_id).links
    return sorted((x.relation, x.target_ref, x.description, x.origin) for x in links)


def _bob_links(kind: str, bead: str | None, **target: Any) -> tuple[BeadDraftLink, ...]:
    """What production drafts for one managed line of ``kind`` to a task with a bead."""
    world = LinkWorld()
    peer = world.peer(bead=bead)
    world.link((kind, world.vault.target(peer, **target)))
    return world.bead_links()


@pytest.mark.contract
@pytest.mark.parametrize(
    ("kind", "words", "relation", "held_by"),
    [
        # A — implemented by → B is stored as B implements A.
        ("links", "implemented by", "implements", "peer"),
        ("linked-from", "implemented by", "implements", "new"),
        ("links", "Superseded by", "supersedes", "peer"),
        ("linked-from", "superseded by", "supersedes", "new"),
        ("links", "tested by", "related", "new"),
        ("linked-from", "tested by", "related", "new"),
        ("depends-on", "depends on", "related", "new"),
        ("blocks", "depends on", "related", "new"),
        ("links", "links to", "related", "new"),
        ("linked-from", "mentions", "related", "new"),
    ],
)
def test_a_bob_link_becomes_one_sase_link(
    store: Path, kind: str, words: str, relation: str, held_by: str
) -> None:
    peer = _drafted(store, 2)
    target: dict[str, Any] = {"mention": True} if words == "mentions" else {}
    sentence = ""
    if words.casefold().endswith(" by"):
        target = {"label": words, "label_description": "The epic built it."}
        sentence = " · The epic built it."
    new = _drafted(store, 3, _bob_links(kind, peer, **target))

    left, right = (peer, new) if kind in {"linked-from", "blocks"} else (new, peer)
    holder, other = (new, peer) if held_by == "new" else (peer, new)
    reason = f"{left} — {words} → {right}{sentence}"
    assert _links_of(store, holder) == [(relation, f"bead:{other}", reason, "derived")]
    assert _links_of(store, other) == []


@pytest.mark.contract
@pytest.mark.parametrize("label", ["implemented by", "tested by", None])
def test_a_bead_in_another_store_gets_this_side_only(
    store: Path, label: str | None
) -> None:
    extra = {} if label is None else {"label": label}
    new = _drafted(store, 3, _bob_links("links", "bob-cli-15m.1", **extra))
    assert _links_of(store, new) == [
        (
            "related",
            "bead:bob-cli-15m.1",
            f"{new} — {label or 'links to'} → bob-cli-15m.1",
            "derived",
        )
    ]
    # Read from the other end, this bead does the implementing, so it can say so.
    if label == "implemented by":
        links = _bob_links("linked-from", "bob-cli-15m.1", label=label)
        ((relation, ref, why, _origin),) = _links_of(
            store, own := _drafted(store, 4, links)
        )
        assert (relation, ref) == ("implements", "bead:bob-cli-15m.1")
        assert why == f"bob-cli-15m.1 — implemented by → {own}"


@pytest.mark.contract
def test_a_link_to_no_bead_of_this_store_is_skipped(store: Path) -> None:
    peer = _drafted(store, 2)
    gone = f"{peer.rpartition('-')[0]}-zzzz"
    new = _drafted(store, 3, (*_bob_links("links", gone), *_bob_links("links", peer)))
    # The dead ID leaves nothing dangling, and never stops the next link.
    assert [link[1] for link in _links_of(store, new)] == [f"bead:{peer}"]


@pytest.mark.contract
@pytest.mark.parametrize("held_by", ["own", "peer"])
@pytest.mark.parametrize("relation", ["related", "implements"])
@pytest.mark.parametrize("label", ["implemented by", "tested by"])
def test_a_hand_made_link_keeps_its_reason(
    store: Path, held_by: str, relation: str, label: str
) -> None:
    from sase.bead.cli_common import bead_store_mutation

    own, peer = _drafted(store, 2), _drafted(store, 3)
    source, target = (own, peer) if held_by == "own" else (peer, own)
    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        mutation.project.add_link(source, f"bead:{target}", relation, "Mine, by hand.")
        mutation.commit("link by hand")
    before = _links_of(store, own), _links_of(store, peer)
    assert [link[2:] for links in before for link in links] == [
        ("Mine, by hand.", "manual")
    ]

    for bead, other in ((own, peer), (peer, own)):
        with bead_store_mutation(cwd=store, no_push=True) as mutation:
            sase_api._write_bob_links(
                mutation.project, bead, _bob_links("links", other, label=label)
            )
    assert (_links_of(store, own), _links_of(store, peer)) == before


@pytest.mark.contract
@pytest.mark.parametrize("interrupted", [False, True])
def test_a_redo_of_a_bead_with_implements_links(store: Path, interrupted: bool) -> None:
    """The new generation gets its own links, and the prior one keeps its own."""
    peer = _drafted(store, 2)
    links = _bob_links("links", peer, label="implemented by")
    prior = _drafted(store, 3, links)

    digest = request_digest("00000000-0000-4000-8000-000000000004")
    fields = bob_task_fields(request_digest=digest, generation=2)
    if interrupted:
        # A crash left the bead without its lineage; the retry writes both.
        new = _drafted(store, 4, fields=fields)
        retry = _draft(
            "Task 4",
            external_ref=f"bob:req:{digest}",
            fields=fields,
            links=links,
            derives_from=prior,
        )
        assert draft_in_store(store, retry.external_ref, retry).repaired is True
    else:
        new = _drafted(store, 4, links, fields=fields, derives_from=prior)

    assert _links_of(store, peer) == [
        (
            "implements",
            f"bead:{bead}",
            f"{bead} — implemented by → {peer}",
            "derived",
        )
        for bead in (prior, new)
    ]
    assert [link[:2] for link in _links_of(store, new)] == [
        ("derives-from", f"bead:{prior}")
    ]
    assert _links_of(store, prior) == []


@pytest.mark.contract
def test_the_longest_reason_fits_the_store(store: Path) -> None:
    peer = _drafted(store, 2)
    words = {"label": "tested by", "label_description": "word " * 100}
    new = _drafted(store, 3, _bob_links("links", peer, **words))
    ((*_, why, _origin),) = _links_of(store, new)
    assert LINK_REASON_CHARS - 1 <= len(why) <= LINK_REASON_CHARS
    assert why.endswith("…")
    assert why.startswith(f"{new} — tested by → {peer} · word word")


def test_a_reason_never_cuts_an_id() -> None:
    (link,) = _bob_links(
        "linked-from", "sase-2", label="é" * 300, label_description="Never shown."
    )
    why = link.reason("sase-99z.1.4")
    assert len(why) == LINK_REASON_CHARS
    assert why.startswith("sase-2 — éé") and why.endswith("é… → sase-99z.1.4")


@pytest.mark.contract
def test_a_failing_link_never_fails_the_draft(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead.project import BeadProject

    peer = _drafted(store, 2)

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("no links today")

    monkeypatch.setattr(BeadProject, "add_link", broken)
    new = _drafted(store, 3, _bob_links("links", peer))
    assert _links_of(store, new) == []


@pytest.mark.contract
def test_a_draft_names_the_links_it_could_not_write(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead.project import BeadProject

    peer = _drafted(store, 2)
    gone = f"{peer.rpartition('-')[0]}-zzzz"
    links = (*_bob_links("links", gone), *_bob_links("links", peer))

    def unlinked(n: int) -> frozenset[str]:
        digest = request_digest(f"00000000-0000-4000-8000-{n:012d}")
        fields = bob_task_fields(request_digest=digest, generation=1)
        draft = _draft(external_ref=f"bob:req:{digest}", fields=fields, links=links)
        return draft_in_store(store, draft.external_ref, draft).unlinked

    assert unlinked(3) == {gone}
    monkeypatch.setattr(BeadProject, "add_link", _refuses)
    assert unlinked(4) == {gone, peer}


# --------------------------------------------------------------------------- #
# A bead whose ID another machine published first
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Machine:
    """One machine's clone of a shared bead store, and its right to write there."""

    root: Path
    context: Any

    @property
    def clone(self) -> Path:
        return self.root / ".sase" / "sdd"

    def draft(
        self, n: int, links: tuple[BeadDraftLink, ...] = (), **changes: Any
    ) -> DraftResult:
        """Draft the bead of synthetic request ``n``."""
        digest = request_digest(f"00000000-0000-4000-8000-{n:012d}")
        fields = bob_task_fields(request_digest=digest, generation=1)
        values: dict[str, Any] = {"fields": fields, "links": links}
        draft = _draft(
            f"Task {n}", external_ref=f"bob:req:{digest}", **(values | changes)
        )
        return draft_in_store(
            self.root, draft.external_ref, draft, operation_context=self.context
        )

    def drafted(self, n: int, links: tuple[BeadDraftLink, ...] = ()) -> str:
        created = self.draft(n, links).created
        assert created is not None
        return created.id

    @contextmanager
    def open_store(self, project: str) -> Iterator[tuple[Path, Path, Any]]:
        yield self.root, self.clone / "beads", self.context

    def beads(self) -> SaseBeads:
        return SaseBeads(open_store=self.open_store)

    def update(self, bead_id: str, update: TaskUpdate) -> TaskUpdated:
        return sase_api.update_task_in_store(
            self.root, bead_id, update, operation_context=self.context
        )

    def link_by_hand(self, source: str, target: str, relation: str) -> None:
        from sase.bead.cli_common import bead_store_mutation

        with bead_store_mutation(
            cwd=self.root,
            no_push=True,
            mutation_origin="machine",
            operation_context=self.context,
        ) as mutation:
            mutation.project.add_link(
                source, f"bead:{target}", relation, "Mine, by hand."
            )
            mutation.commit("link by hand")
        self.push()

    def push(self) -> None:
        _run(["git", "push", "-q"], self.clone)

    def pull(self) -> None:
        _run(["git", "pull", "-q", "--ff-only"], self.clone)

    def commits(self) -> int:
        return int(_run(["git", "rev-list", "--count", "HEAD"], self.clone).stdout)

    def links(self) -> dict[str, list[tuple[str, str, str, str]]]:
        """:func:`_links_of` for each bead that has a link."""
        from sase.bead.cli_common import bead_store_mutation

        with bead_store_mutation(cwd=self.root, no_push=True) as mutation:
            beads = [str(issue.id) for issue in mutation.project.list_issues()]
        return {bead: links for bead in beads if (links := _links_of(self.root, bead))}


@pytest.fixture
def machines(store: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[_Machine, _Machine]:
    """Two machines that share one bead store through a bare remote.

    Neither knows what the other has not pushed, so both give a new bead the same ID.
    """
    from sase.bead.project import BeadProject
    from sase.workspace_provider.ownership import (
        AccessKind,
        MutationOrigin,
        OperationContext,
    )

    # sase signs an agent's commits with an identity that this home does not have.
    for key in ("SASE_AGENT", "SASE_AGENT_NAME", "SASE_MONITOR_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("SASE_ARTIFACTS_DIR", raising=False)
    base = store.parent / f"{store.name}-shared"
    remote, seed = base / "demo.git", base / "demo"
    seed.mkdir(parents=True)
    _run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], base)
    _run(["git", "init", "-q", "-b", "main"], seed)
    with BeadProject.init(seed, beads_dirname="beads"):
        pass
    (seed / ".gitignore").write_text("beads/beads.db*\n")
    _run(["git", "add", "."], seed)
    _run(["git", "commit", "-q", "-m", "seed"], seed)
    _run(["git", "push", "-q", str(remote), "main"], seed)

    def machine(name: str) -> _Machine:
        root = base / name
        (root / ".sase").mkdir(parents=True)
        _run(["git", "init", "-q"], root)
        _run(["git", "clone", "-q", str(remote), ".sase/sdd"], root)
        record = {"schema_version": 1, "storage": "local"}
        (root / ".sase" / "sdd-store.json").write_text(json.dumps(record))
        context = OperationContext(
            project="demo",
            access_kind=AccessKind.LEASED_OPERATIONAL,
            mutation_origin=MutationOrigin.MACHINE,
            workspace_num=10,
            checkout_dir=root,
            primary_checkout_dir=base / "primary",
            claim_pid=os.getpid(),
        )
        return _Machine(root, context)

    return machine("ours"), machine("theirs")


@pytest.mark.contract
def test_confirm_run_publishes_a_local_draft_without_a_target(
    machines: tuple[_Machine, _Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    ours, theirs = machines
    with monkeypatch.context() as interrupted:
        interrupted.setattr(sase_api, "_publish", lambda *_: (False, str))
        result = ours.draft(1)
    run = result.created
    assert run is not None and not result.published and run.works_on is None
    theirs.pull()
    assert theirs.beads().bead("demo", run.id) is None
    assert ours.beads().confirm_run("demo", run) == run.id
    theirs.pull()
    assert theirs.beads().bead("demo", run.id) == run
    assert ours.beads().confirm_run("demo", run) == run.id


def _run_on(machine: _Machine, number: int, named: WorksOn) -> BeadRecord:
    result = machine.draft(number, works_on=named)
    assert result.published and result.created is not None
    assert result.created.works_on == named
    return result.created


def _attach(machine: _Machine, run: BeadRecord) -> Any:
    assert run.works_on is not None
    return machine.beads().attach("demo", run.id, run.works_on, run.external_ref)


@pytest.mark.contract
@pytest.mark.parametrize("end", ["delivered", "failed", "by hand", "other run"])
def test_redo_publishes_one_blocked_target_in_one_commit(
    machines: tuple[_Machine, _Machine], end: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead.cli_common import bead_store_mutation
    from sase.bead.project import BeadProject

    ours, peer = machines
    target = _sase_task(ours.root, "Fix the timer", context=ours.context)
    ours.push()
    named = WorksOn(target, "when_done")
    old = _run_on(ours, 1, named)
    assert _attach(ours, old) is None
    if end != "failed":
        with bead_store_mutation(
            cwd=ours.root, no_push=True, operation_context=ours.context
        ) as mutation:
            if end == "by hand":
                mutation.project.close([target], reason="fixed separately")
            else:
                mutation.project.record_return(
                    old.id,
                    outcome="done",
                    summary="Fixed",
                    verify="Checked",
                    no_evidence="Local test",
                )
                mutation.project.close([old.id])
                assert (
                    mutation.project.show(target).close_reason
                    == f"delivered by {old.id}"
                )
            mutation.commit("finish first run")
        ours.push()
    new = _run_on(ours, 2, named)
    original = BeadProject.open

    def reopen(store: Any, bead_id: str, **kw: Any) -> Any:
        assert new.id in BeadRecord.of(store.show(bead_id)).dependencies
        return original(store, bead_id, **kw)

    monkeypatch.setattr(BeadProject, "open", reopen)
    before = ours.commits()
    for _ in range(2):
        result = ours.beads().attach(
            "demo",
            new.id,
            named,
            new.external_ref,
            redo={old.id: old.external_ref if end != "other run" else "bob:req:stale"},
        )
        if end in ("by hand", "other run"):
            assert result and result.code == "for_closed"
        else:
            assert result is None
    peer.pull()
    found = peer.beads().named_bead("demo", target)
    assert found is not None
    if end in ("by hand", "other run"):
        assert found.record.is_closed and new.id not in found.record.dependencies
        assert peer.commits() == before
    else:
        assert peer.commits() == before + 1
        assert found.record.status == ("ready" if end == "delivered" else "open")
        assert [b.id for b in found.blockers] == [new.id]
        prior = peer.beads().bead("demo", old.id)
        assert prior is not None and prior.is_closed
        assert prior.resolution == ("done" if end == "delivered" else "superseded")


@pytest.mark.contract
@pytest.mark.parametrize("older_first", [False, True])
def test_first_dependency_to_reach_the_remote_wins(
    machines: tuple[_Machine, _Machine],
    monkeypatch: pytest.MonkeyPatch,
    older_first: bool,
) -> None:
    """Both see a free bead and commit locally before either push lands."""
    older, newer = machines
    target = _sase_task(older.root, "Fix the timer", context=older.context)
    older.push()
    named = WorksOn(target, "when_done")
    first = _run_on(older, 1, named)
    newer.pull()
    second = _run_on(newer, 2, named)
    older.pull()
    winner, loser = (older, first), (newer, second)
    if not older_first:
        winner, loser = loser, winner
    publish = sase_api._publish
    raced = False

    def interleave(directory: Path, bead_id: str) -> Any:
        nonlocal raced
        if not raced:
            raced = True
            assert _attach(*winner) is None
        return publish(directory, bead_id)

    monkeypatch.setattr(sase_api, "_publish", interleave)
    refused = _attach(*loser)
    assert raced and refused.code == "for_taken"
    assert winner[1].id in refused.message
    for machine in machines:
        bead = machine.beads().bead("demo", target, fresh=True)
        assert bead and bead.dependencies == (winner[1].id,)
    assert _attach(*loser).code == "for_taken"
    assert _attach(*winner) is None


@pytest.mark.contract
def test_renumbered_run_attaches_only_its_published_id(
    machines: tuple[_Machine, _Machine],
) -> None:
    ours, theirs = machines
    assert sase_api.bead_attach_available()
    target = _sase_task(ours.root, "Fix the timer", context=ours.context)
    ours.push()
    theirs.pull()
    taken = theirs.drafted(1)
    run = _run_on(ours, 2, WorksOn(target, "never"))
    assert run.id != taken
    before = ours.commits()
    assert _attach(ours, run) is None
    assert _attach(ours, run) is None
    assert ours.commits() == before + 1
    theirs.pull()
    bead = theirs.beads().bead("demo", target)
    assert bead and bead.dependencies == (run.id,)
    assert theirs.beads().confirm_run("demo", run) == run.id


@pytest.mark.contract
@pytest.mark.parametrize("step", [1, 2, 3, 4])
def test_retry_after_an_interrupted_attachment(
    machines: tuple[_Machine, _Machine],
    monkeypatch: pytest.MonkeyPatch,
    step: int,
) -> None:
    from sase.bead.project import BeadProject

    ours, theirs = machines
    target = _sase_task(ours.root, "Fix the timer", context=ours.context)
    ours.push()
    run = _run_on(ours, 1, WorksOn(target, "when_done"))
    before = ours.commits()
    publish = sase_api._publish

    def crash(*args: Any) -> None:
        raise RuntimeError("interrupted")

    def pushed(*args: Any) -> None:
        publish(*args)
        crash()

    with monkeypatch.context() as faults, pytest.raises(SaseApiError):
        if step == 1:  # after refresh
            faults.setattr(BeadProject, "add_dependency", crash)
        elif step == 2:  # after commit, no push
            faults.setattr(sase_api, "_publish", lambda *_: (False, str))
        elif step == 3:  # after push, before checking the resulting store
            faults.setattr(sase_api, "_publish", pushed)
        else:  # checked the published store, but did not bind
            assert _attach(ours, run) is None
            raise SaseApiError("interrupted")
        _attach(ours, run)
    assert _attach(ours, run) is None
    assert ours.commits() == before + 1
    theirs.pull()
    bead = theirs.beads().bead("demo", target)
    assert bead and bead.dependencies == (run.id,)


def _expected(
    kind: str, label: str, new: str, peer: str
) -> dict[str, list[tuple[str, str, str, str]]]:
    """The one link that ``kind`` and ``label`` make between two beads of a store."""
    left, right = (new, peer) if kind == "links" else (peer, new)
    # B implements A, and any other link is on the bead that was drafted.
    holder, other = (right, left) if label == "implemented by" else (new, peer)
    relation = "implements" if label == "implemented by" else "related"
    reason = f"{left} — {label} → {right}"
    return {holder: [(relation, f"bead:{other}", reason, "derived")]}


@pytest.mark.contract
@pytest.mark.parametrize("kind", ["links", "linked-from"])
@pytest.mark.parametrize("label", ["implemented by", "tested by"])
def test_a_renamed_bead_keeps_its_bob_link(
    machines: tuple[_Machine, _Machine], kind: str, label: str
) -> None:
    ours, theirs = machines
    peer = ours.drafted(2)
    theirs.pull()
    winner = theirs.drafted(3)

    result = ours.draft(4, _bob_links(kind, peer, label=label))
    assert result.created is not None
    new = result.created.id
    assert len({peer, winner, new}) == 3
    assert result.published and result.unlinked == frozenset()
    # Nothing names the ID that the bead lost, on the remote either.
    theirs.pull()
    assert ours.links() == theirs.links() == _expected(kind, label, new, peer)


@pytest.mark.contract
@pytest.mark.parametrize(
    ("label", "held_by"), [("implemented by", "peer"), ("tested by", "winner")]
)
def test_a_repair_keeps_the_links_of_the_bead_that_won(
    machines: tuple[_Machine, _Machine], label: str, held_by: str
) -> None:
    ours, theirs = machines
    peer = ours.drafted(2)
    theirs.pull()
    winner = theirs.drafted(3)
    source, target = (peer, winner) if held_by == "peer" else (winner, peer)
    theirs.link_by_hand(source, target, "related")

    result = ours.draft(4, _bob_links("links", peer, label=label))
    assert result.created is not None and result.unlinked == frozenset()
    expected = _expected("links", label, result.created.id, peer)
    mine = ("related", f"bead:{target}", "Mine, by hand.", "manual")
    expected[source] = sorted([*expected.get(source, []), mine])
    assert ours.links() == expected


@pytest.mark.contract
def test_a_repair_follows_a_linked_bead_that_was_renamed_too(
    machines: tuple[_Machine, _Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The linked bead was not pushed on its own, so one push renames both."""
    ours, theirs = machines
    with monkeypatch.context() as offline:
        offline.setattr(sase_api, "_publish", lambda *_: (False, str))
        peer = ours.drafted(2)
    winners = {theirs.drafted(3), theirs.drafted(4)}
    assert peer in winners

    result = ours.draft(5, _bob_links("links", peer, label="tested by"))
    assert result.created is not None and result.published
    assert result.unlinked == frozenset()
    new = result.created.id
    (((_, target, *_),),) = ours.links().values()
    moved = target.removeprefix("bead:")
    assert len({moved, new} | winners) == 4
    assert ours.links() == _expected("links", "tested by", new, moved)


@pytest.mark.contract
@pytest.mark.parametrize("fault", ["remove_link", "add_link", "commit"])
def test_a_failed_repair_never_fails_the_draft(
    machines: tuple[_Machine, _Machine], monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from sase.bead import cli_common
    from sase.bead.project import BeadProject

    ours, theirs = machines
    peer = ours.drafted(2)
    theirs.pull()
    winner = theirs.drafted(3)
    real = sase_api._publish

    def publish(*args: Any) -> Any:
        """Everything after the first push fails."""
        if fault == "commit":
            monkeypatch.setattr(cli_common, "bead_store_mutation", _refuses)
        else:
            monkeypatch.setattr(BeadProject, fault, _refuses)
        return real(*args)

    monkeypatch.setattr(sase_api, "_publish", publish)
    result = ours.draft(4, _bob_links("links", peer, label="implemented by"))
    assert result.created is not None and result.published
    assert result.created.id not in {peer, winner}
    assert result.unlinked == {peer}


@pytest.mark.contract
def test_a_renamed_redo_that_was_repaired_keeps_its_bob_link(
    machines: tuple[_Machine, _Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead.project import BeadProject

    ours, theirs = machines
    peer, prior = ours.drafted(2), ours.drafted(3)
    theirs.pull()
    links = _bob_links("links", peer, label="implemented by")
    with monkeypatch.context() as crash:
        # A crash left the redo in the store without its lineage, and never committed.
        crash.setattr(BeadProject, "add_link", _refuses)
        with pytest.raises(RuntimeError, match="not today"):
            ours.draft(4, links, derives_from=prior)
    lost = theirs.drafted(5)

    result = ours.draft(4, links, derives_from=prior)
    assert result.repaired and result.published and result.unlinked == frozenset()
    ((new,), found) = [match.id for match in result.matches], ours.links()
    assert new not in {peer, prior, lost}
    ((relation, target, *_),) = found.pop(new)
    assert (relation, target) == ("derives-from", f"bead:{prior}")
    assert found == _expected("links", "implemented by", new, peer)


@pytest.mark.contract
def test_a_draft_that_keeps_its_id_is_pushed_once(
    machines: tuple[_Machine, _Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.bead.sync as bead_sync

    ours, theirs = machines
    peer = ours.drafted(2)
    before = ours.commits()
    pushed: list[str] = []
    real = bead_sync.publish_bead_claim

    def publish(directory: Path, bead_id: str, agent: str) -> Any:
        pushed.append(bead_id)
        return real(directory, bead_id, agent)

    monkeypatch.setattr(bead_sync, "publish_bead_claim", publish)
    new = ours.drafted(3, _bob_links("links", peer, label="implemented by"))
    assert pushed == [new] and ours.commits() == before + 1
    theirs.pull()
    assert theirs.links() == _expected("links", "implemented by", new, peer)


# --------------------------------------------------------------------------- #
# Links that arrive after the draft
# --------------------------------------------------------------------------- #


def _refuses(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("not today")


def _notes_of(store: Path, bead_id: str) -> list[tuple[str, list[str]]]:
    """``(text, attachment names)`` of each note."""
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        notes = mutation.project.show(bead_id).notes
    return [(note.text, [item.name for item in note.attachments]) for note in notes]


def _origins(store: Path, bead_id: str) -> list[tuple[str, str]]:
    """``(operation, origin)`` of each event of the bead, as the store holds them."""
    found = []
    for path in sorted(_beads_dir(store).rglob("*.jsonl")):
        for line in path.read_text().splitlines():
            event = json.loads(line)
            if event.get("issue_id") == bead_id:
                found.append((event["operation"], event.get("origin")))
    return found


def _event_ids(store: Path, bead_id: str) -> list[str]:
    """The ID of every event of the bead so far."""
    return [
        event["event_id"]
        for path in sorted(_beads_dir(store).rglob("*.jsonl"))
        for event in map(json.loads, path.read_text().splitlines())
        if event.get("issue_id") == bead_id
    ]


def _late_note(title: str = "The other task", file: str = "") -> LateLinks:
    """What one late check writes for a linked task that has no bead."""
    world = LinkWorld()
    peer = world.peer(notes=[{"text": "More.", "depth": 1}])
    peer.title = title
    world.link(("links", world.vault.target(peer)))
    (task,) = world.find().tasks
    files = {str(task.link.target.locator): file} if file else {}
    wire = {
        "name": file,
        "sha256": "a" * 64,
        "size_bytes": 5,
        "mime_type": "text/markdown",
        "visibility": "private",
    }
    note = late_note([task], files)
    return LateLinks(note=note, attachments=(wire,) if file else ())


@pytest.mark.contract
@pytest.mark.parametrize("closed", [False, True])
def test_late_links_and_a_note_join_a_bead(store: Path, closed: bool) -> None:
    peer, own = _drafted(store, 2), _drafted(store, 3)
    if closed:
        sase_api.close_in_store(store, own, reason="over")
    links = _bob_links("links", peer, label="tested by")
    late = replace(_late_note(file="linked-peer.md"), links=links)
    result = add_late_links_in_store(store, own, late)
    assert result == LateResult(frozenset({peer}), True, links_added=1, notes_added=1)
    reason = f"{own} — tested by → {peer}"
    assert _links_of(store, own) == [("related", f"bead:{peer}", reason, "derived")]
    assert _notes_of(store, own) == [(late.note, ["linked-peer.md"])]

    # The same again finds both in place.
    again = add_late_links_in_store(store, own, late)
    assert again == LateResult(frozenset({peer}), True)
    assert len(_notes_of(store, own)) == len(_links_of(store, own)) == 1


@pytest.mark.contract
def test_a_late_write_says_that_it_came_from_another_app(store: Path) -> None:
    """An agent must read a note from ``bridge``, as it must one from Bryan."""
    peer, own = _drafted(store, 2), _drafted(store, 3)
    before = _origins(store, own)
    late = replace(_late_note(), links=_bob_links("links", peer))
    add_late_links_in_store(store, own, late)
    added = dict(_origins(store, own)[len(before) :])
    # sase asks nobody to read a link, so it stores no origin with one.
    assert added == {"link_added": None, "note_appended": "bridge"}


@pytest.mark.contract
def test_words_in_a_late_title_stay_words(store: Path) -> None:
    """A title that names an attachment must not break the one the note really has."""
    own = _drafted(store, 3)
    late = _late_note("Fix @attachment:gone.md and #plan", file="linked-peer.md")
    assert add_late_links_in_store(store, own, late).noted
    ((text, files),) = _notes_of(store, own)
    assert "Fix @attachment:gone.md and #plan" in text and files == ["linked-peer.md"]


@pytest.mark.contract
def test_a_late_link_never_touches_one_made_by_hand(store: Path) -> None:
    from sase.bead.cli_common import bead_store_mutation

    peer, own = _drafted(store, 2), _drafted(store, 3)
    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        mutation.project.add_link(peer, f"bead:{own}", "related", "Mine, by hand.")
        mutation.commit("link by hand")
    before = _links_of(store, own), _links_of(store, peer)
    for bead, other in ((own, peer), (peer, own)) * 2:
        links = _bob_links("links", other, label="tested by")
        result = add_late_links_in_store(store, bead, LateLinks(links))
        assert result == LateResult(frozenset({other}))
    assert (_links_of(store, own), _links_of(store, peer)) == before


@pytest.mark.contract
@pytest.mark.parametrize("before_run", [False, True])
def test_a_note_never_lands_on_a_bead_that_is_being_worked_on(
    store: Path, before_run: bool
) -> None:
    own = _drafted(store, 3)
    sase_api.assign_in_progress_in_store(store, own, assignee="k3")
    late = replace(_late_note(), before_run=before_run)
    result = add_late_links_in_store(store, own, late)
    # Once the run is over, the caller says so, whatever status it left behind.
    assert (result.noted, result.failed) == (not before_run, 0)
    assert len(_notes_of(store, own)) == int(not before_run)


@pytest.mark.contract
def test_a_refused_late_write_is_counted(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead.project import BeadProject

    peer, own = _drafted(store, 2), _drafted(store, 3)
    gone = f"{peer.rpartition('-')[0]}-zzzz"
    links = (*_bob_links("links", peer), *_bob_links("links", gone))
    late = replace(_late_note(), links=links)
    with monkeypatch.context() as patch:
        patch.setattr(BeadProject, "add_link", _refuses)
        patch.setattr(BeadProject, "append_note", _refuses)
        assert add_late_links_in_store(store, own, late) == LateResult(failed=2)
    assert _links_of(store, own) == [] and _notes_of(store, own) == []
    # A bead this store does not have yet is left for a later check.
    result = add_late_links_in_store(store, own, late)
    assert result == LateResult(frozenset({peer}), True, links_added=1, notes_added=1)


@pytest.mark.contract
def test_a_late_note_does_not_hide_the_beads_own(store: Path) -> None:
    """Recovery compares the first note about the task itself."""
    own = _drafted(store, 3)
    add_late_links_in_store(store, own, _late_note(file="linked-peer.md"))
    record = sase_api.bead_in_store(store, own)
    assert record is not None
    assert (record.initial_note, record.attachments) == ("", ())


@pytest.mark.contract
def test_a_late_write_hints_the_primary_only_when_it_wrote(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.bead.background_store as background_store

    hinted: list[str] = []
    monkeypatch.setattr(
        background_store, "schedule_beads_sidecar_convergence", hinted.append
    )
    own = _drafted(store, 3)
    with _opener_for(store) as (opener, _calls):
        beads = SaseBeads(open_store=opener)
        for _ in range(2):
            assert beads.add_late_links("gh_o__p", own, _late_note()).noted
        with pytest.raises(SaseApiError):
            beads.add_late_links("gh_o__p", "nobody-1", _late_note())
    assert hinted == ["gh_o__p"]


# --------------------------------------------------------------------------- #
# A task that changes after the draft
# --------------------------------------------------------------------------- #

needs_task_updates = pytest.mark.skipif(
    not sase_api.task_updates_available(),
    reason="this sase cannot change a bead's task text",
)
needs_contributions = pytest.mark.skipif(
    not sase_api.contributions_available(),
    reason="this sase does not say what the followers of a bead did",
)
WET, DRY = "Water the plants", "Water the plants\n\nNotes:\n- Not the cactus."
CHANGED_NOTE = f"{UPDATE_LEAD}\n\n+ Not the cactus."


def _wire(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "sha256": "b" * 64,
        "size_bytes": 5,
        "mime_type": "image/png",
        "visibility": "private",
    }


def _changed(**values: Any) -> TaskUpdate:
    return TaskUpdate(**({"text": DRY, "replaces": WET, "note": CHANGED_NOTE} | values))


def _with_task(n: int, text: str = WET) -> dict[str, Any]:
    """The fields of synthetic request ``n``, whose bead holds a task text."""
    digest = request_digest(f"00000000-0000-4000-8000-{n:012d}")
    return {
        "fields": bob_task_fields(request_digest=digest, generation=1, bob_task=text)
    }


def _record(store: Path, bead_id: str) -> BeadRecord:
    record = bead_in_store(store, bead_id)
    assert record is not None
    return record


@pytest.mark.contract
@needs_task_updates
def test_a_changed_task_is_one_commit_that_reminds_once(
    machines: tuple[_Machine, _Machine],
) -> None:
    ours, theirs = machines
    created = ours.draft(3, **_with_task(3)).created
    assert created is not None
    own, before = created.id, ours.commits()
    events = _origins(ours.root, own)
    result = ours.update(own, _changed(launched=True, title="Water some plants"))
    assert result.current and result.published and len(result.note_ids) == 1
    assert ours.commits() == before + 1

    theirs.pull()
    record = _record(theirs.root, own)
    assert record.fields["bob_task"] == DRY and record.title == "Water some plants"
    # The rest of the bead is as it was drafted.
    assert record.fields == {**created.fields, "bob_task": DRY}
    assert _notes_of(theirs.root, own) == [(CHANGED_NOTE, [])]
    # Only the note is a change that the agent has to read.
    added = _origins(ours.root, own)[len(events) :]
    assert [origin for _, origin in added if origin == "bridge"] == ["bridge"]
    assert dict(added)["note_appended"] == "bridge"
    assert {origin for name, origin in added if name != "note_appended"} == {"host"}


@pytest.mark.contract
@needs_task_updates
@pytest.mark.parametrize("fault", ["text", "commit", "push", "ledger"])
def test_a_crash_at_any_point_ends_with_one_note(
    machines: tuple[_Machine, _Machine], monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """The next tick reads the bead again, and finishes what was begun."""
    from sase.bead import cli_common
    from sase.bead.project import BeadProject

    ours, theirs = machines
    created = ours.draft(3, **_with_task(3)).created
    assert created is not None
    own, before = created.id, ours.commits()
    note = f"{CHANGED_NOTE}\n\n@attachment:image-1.png"
    wires = (_wire("image-1.png"),)
    update = _changed(launched=True, note=note, attachments=wires)
    with monkeypatch.context() as crash:
        if fault == "text":  # The note is written, and the new text is not.
            crash.setattr(BeadProject, "update", _refuses)
        elif fault == "commit":
            real = cli_common.bead_store_mutation

            @contextmanager
            def lost(**values: Any) -> Iterator[Any]:
                with real(**values) as mutation:
                    yield SimpleNamespace(project=mutation.project, commit=_refuses)

            crash.setattr(cli_common, "bead_store_mutation", lost)
        elif fault == "push":
            crash.setattr(sase_api, "_publish", _refuses)
        if fault == "ledger":
            ours.update(own, update)
        else:
            with pytest.raises(RuntimeError, match="not today"):
                ours.update(own, update)

    on_bead = _record(ours.root, own).fields["bob_task"]
    assert on_bead == (WET if fault == "text" else DRY)
    again = update if on_bead == WET else TaskUpdate(DRY, DRY, launched=True)
    result = ours.update(own, again)
    assert result.current and result.published and len(result.note_ids) == 1
    assert ours.commits() == before + 1
    assert _run(["git", "status", "--porcelain"], ours.clone).stdout == ""
    theirs.pull()
    assert _record(theirs.root, own).fields["bob_task"] == DRY
    assert _notes_of(theirs.root, own) == [(note, ["image-1.png"])]

    # Once the ledger knows the note, there is nothing more to find or to write.
    known = frozenset(result.note_ids)
    rest = replace(again, text=DRY, replaces=DRY, known_notes=known)
    assert ours.update(own, rest).note_ids == ()
    assert ours.commits() == before + 1


@pytest.mark.contract
@needs_task_updates
def test_the_same_change_twice_is_two_notes(store: Path) -> None:
    own = _drafted(store, 3, **_with_task(3))
    known: frozenset[str] = frozenset()
    for _ in range(2):
        update = _changed(launched=True, known_notes=known)
        known |= set(sase_api.update_task_in_store(store, own, update).note_ids)
        back = TaskUpdate(WET, DRY, launched=True, known_notes=known)
        assert sase_api.update_task_in_store(store, own, back).current
    assert len(known) == len(_notes_of(store, own)) == 2


@pytest.mark.contract
@needs_task_updates
@pytest.mark.parametrize("files", [False, True])
def test_a_change_before_the_launch_reminds_nobody(store: Path, files: bool) -> None:
    own = _drafted(store, 3, **_with_task(3))
    before = len(_origins(store, own))
    wires = (_wire("image-1.png"),) if files else ()
    result = sase_api.update_task_in_store(store, own, _changed(attachments=wires))
    assert result.current and result.note_ids == ()
    note = f"{sase_api.NEW_FILES_LEAD}\n\n@attachment:image-1.png"
    assert _notes_of(store, own) == ([(note, ["image-1.png"])] if files else [])
    assert {origin for _, origin in _origins(store, own)[before:]} == {"host"}
    record = _record(store, own)
    assert set(record.files) == ({"image-1.png"} if files else set())
    # Recovery compares a bead with its draft, and that had no such note.
    assert (record.initial_note, record.attachments) == ("", ())


@pytest.mark.contract
@needs_task_updates
def test_a_bead_with_an_agent_is_told_whatever_the_ledger_knows(store: Path) -> None:
    own = _drafted(store, 3, **_with_task(3))
    sase_api.assign_in_progress_in_store(store, own, assignee="k3")
    result = sase_api.update_task_in_store(store, own, _changed(launched=False))
    assert len(result.note_ids) == 1
    assert dict(_origins(store, own))["note_appended"] == "bridge"


@pytest.mark.contract
@needs_task_updates
@pytest.mark.parametrize("why", ["closed", "changed"])
def test_a_bead_that_moved_on_is_left_alone(store: Path, why: str) -> None:
    text = WET if why == "closed" else "Water nothing"
    own = _drafted(store, 3, **_with_task(3, text))
    if why == "closed":
        close_in_store(store, own, reason="over")
    result = sase_api.update_task_in_store(store, own, _changed(launched=True))
    assert result == TaskUpdated()
    assert _record(store, own).fields["bob_task"] == text
    assert _notes_of(store, own) == []


@pytest.mark.contract
@needs_task_updates
def test_the_agent_is_signalled_once_the_change_is_out(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.bead.background_store as background_store
    from sase.bead.changes import signals

    hinted: list[str] = []
    signalled: list[list[str]] = []
    monkeypatch.setattr(
        background_store, "schedule_beads_sidecar_convergence", hinted.append
    )
    monkeypatch.setattr(
        signals, "publish_changes", lambda _dir, beads: signalled.append(list(beads))
    )
    own = _drafted(store, 3, **_with_task(3))
    signalled.clear()
    with _opener_for(store) as (opener, _calls):
        beads = SaseBeads(open_store=opener)
        with monkeypatch.context() as offline:
            offline.setattr(sase_api, "_publish", lambda *_: (False, str))
            assert not beads.update_task("gh_o__p", own, _changed()).published
        assert signalled == []
        done = beads.update_task("gh_o__p", own, TaskUpdate(DRY, DRY))
        assert done.published and signalled == [[own]]
        # A bead that says something else is not touched, and nobody hears of it.
        stale = TaskUpdate("Water", "Never said")
        assert beads.update_task("gh_o__p", own, stale) == TaskUpdated()
        with pytest.raises(SaseApiError):
            beads.update_task("gh_o__p", "nobody-1", _changed())
    assert signalled == [[own]] and hinted == ["gh_o__p"] * 2


def _child_epic(store: Path, bead_id: str) -> str:
    """The epic that ``bead_id``'s plan became."""
    from sase.bead.cli_common import bead_store_mutation
    from sase.bead.model import BeadTier, IssueType

    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        epic = mutation.project.create(
            title="Child epic",
            issue_type=IssueType.PLAN,
            tier=BeadTier.EPIC,
            parent_id=bead_id,
            creation_reason="Contract test",
        ).id
        mutation.commit("chore(beads): add a child epic")
    return str(epic)


@pytest.mark.contract
@needs_task_updates
def test_a_bead_is_told_once_that_its_task_is_done(
    machines: tuple[_Machine, _Machine],
) -> None:
    ours, theirs = machines
    created = ours.draft(3, **_with_task(3)).created
    assert created is not None
    own, before = created.id, ours.commits()
    first, again = (
        sase_api.remind_done_in_store(
            ours.root, own, DONE_NOTE, operation_context=ours.context
        )
        for _ in range(2)
    )
    assert first.current and first.published and len(first.note_ids) == 1
    assert again == first and ours.commits() == before + 1
    theirs.pull()
    assert _notes_of(theirs.root, own) == [(DONE_NOTE, [])]
    assert dict(_origins(theirs.root, own))["note_appended"] == "bridge"
    # Neither the text nor what recovery compares with the draft has changed.
    record = _record(theirs.root, own)
    assert record.fields == created.fields and record.initial_note == ""


@pytest.mark.contract
@needs_task_updates
def test_a_bead_that_is_over_hears_nothing(store: Path) -> None:
    own = _drafted(store, 3, **_with_task(3))
    close_in_store(store, own, reason="over")
    assert sase_api.remind_done_in_store(store, own, DONE_NOTE) == TaskUpdated()
    assert _notes_of(store, own) == []


@pytest.mark.contract
@needs_task_updates
@pytest.mark.parametrize("fault", ["none", "commit", "push", "ledger"])
def test_an_epic_gets_each_note_once(
    machines: tuple[_Machine, _Machine], monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from sase.bead import cli_common

    ours, theirs = machines
    created = ours.draft(3, **_with_task(3)).created
    assert created is not None
    own = created.id
    note = f"{CHANGED_NOTE}\n\n{UPDATE_CLOSING}\n\n@attachment:image-1.png"
    wires = (_wire("image-1.png"),)
    first = ours.update(own, _changed(launched=True, note=note, attachments=wires))
    second = ours.update(
        own,
        TaskUpdate(
            WET,
            DRY,
            note=f"{UPDATE_LEAD}\n\n{UPDATE_CLOSING}",
            launched=True,
            known_notes=frozenset(first.note_ids),
        ),
    )
    note_ids = [*first.note_ids, *second.note_ids]
    assert len(note_ids) == 2
    epic = _child_epic(ours.root, own)
    before, on_bead = ours.commits(), _notes_of(ours.root, own)

    def copied(known: Sequence[str] = ()) -> sase_api.NotesCopied:
        return sase_api.copy_notes_in_store(
            ours.root, own, epic, note_ids, known=known, operation_context=ours.context
        )

    with monkeypatch.context() as crash:
        if fault == "commit":
            real = cli_common.bead_store_mutation

            @contextmanager
            def lost(**values: Any) -> Iterator[Any]:
                with real(**values) as mutation:
                    yield SimpleNamespace(project=mutation.project, commit=_refuses)

            crash.setattr(cli_common, "bead_store_mutation", lost)
        elif fault == "push":
            crash.setattr(sase_api, "_publish", _refuses)
        if fault == "ledger":
            copied()
        elif fault != "none":
            with pytest.raises(RuntimeError, match="not today"):
                copied()

    result = copied()
    assert result.published and list(result.copies) == note_ids
    assert ours.commits() == before + 1
    assert _run(["git", "status", "--porcelain"], ours.clone).stdout == ""
    theirs.pull()
    # The epic names the same file, and says whose Bob Task section is meant.
    named = UPDATE_CLOSING.replace("section", f"section of {own}")
    assert _notes_of(theirs.root, epic) == [
        (note.replace(UPDATE_CLOSING, named), ["image-1.png"]),
        (f"{UPDATE_LEAD}\n\n{named}", []),
    ]
    assert _notes_of(theirs.root, own) == on_bead
    noted = [who for name, who in _origins(ours.root, epic) if name == "note_appended"]
    assert noted == ["bridge", "bridge"]


@pytest.mark.contract
@needs_task_updates
def test_the_same_words_twice_are_two_notes_on_the_epic(store: Path) -> None:
    own = _drafted(store, 3, **_with_task(3))
    epic = _child_epic(store, own)
    known: list[str] = []
    notes: list[str] = []
    for _ in range(2):
        update = _changed(launched=True, known_notes=frozenset(notes))
        (note,) = sase_api.update_task_in_store(store, own, update).note_ids
        copies = sase_api.copy_notes_in_store(store, own, epic, [note], known=known)
        known += copies.copies.values()
        notes.append(note)
        back = TaskUpdate(WET, DRY, launched=True, known_notes=frozenset(notes))
        assert sase_api.update_task_in_store(store, own, back).current
    assert len(set(known)) == len(_notes_of(store, epic)) == 2


@pytest.mark.contract
@needs_task_updates
def test_an_epic_that_closed_in_the_meantime_gets_no_note(store: Path) -> None:
    own = _drafted(store, 3, **_with_task(3))
    epic = _child_epic(store, own)
    result = sase_api.update_task_in_store(store, own, _changed(launched=True))
    close_in_store(store, epic, reason="over")
    copied = sase_api.copy_notes_in_store(store, own, epic, result.note_ids)
    assert copied == sase_api.NotesCopied() and _notes_of(store, epic) == []


@pytest.mark.contract
@needs_task_updates
def test_a_note_is_read_when_every_agent_has_read_it(store: Path) -> None:
    from sase.bead.changes.session import change_session_id
    from sase.core.bead_changes_facade import update_session_record

    own = _drafted(store, 3, **_with_task(3))
    before = _event_ids(store, own)
    (note,) = sase_api.update_task_in_store(
        store, own, _changed(launched=True)
    ).note_ids
    beads_dir = _beads_dir(store)

    def reads() -> sase_api.NoteRead:
        found = sase_api.note_reads_in_store(beads_dir, {own: [note]})
        assert list(found) == [note]
        return found[note]

    def step(agent: str, **events: list[str]) -> None:
        steps = {f"{name}_event_ids": ids for name, ids in events.items()}
        update_session_record(change_session_id(agent), own, **steps)

    assert reads() == sase_api.NoteRead()
    step("planner", baseline=before)
    step("helper", baseline=before)
    assert not reads().read
    step("planner", shown=[note])
    step("planner", read=[note])
    assert not reads().read
    # One that began to finish before never sees it, so nobody waits for that.
    step("helper", cutoff=before)
    seen = reads()
    assert seen.read and seen.at is not None and seen.at.utcoffset() == timedelta(0)


@pytest.mark.contract
@needs_task_updates
def test_a_note_that_came_too_late_is_read_by_the_next_agent(store: Path) -> None:
    from sase.bead.changes.session import change_session_id
    from sase.core.bead_changes_facade import update_session_record

    own = _drafted(store, 3, **_with_task(3))
    before = _event_ids(store, own)
    planner, coder = map(change_session_id, ("planner", "coder"))
    update_session_record(planner, own, baseline_event_ids=before)
    update_session_record(planner, own, cutoff_event_ids=before)
    (note,) = sase_api.update_task_in_store(
        store, own, _changed(launched=True)
    ).note_ids
    wanted = {own: [note]}
    reads = sase_api.note_reads_in_store
    assert reads(_beads_dir(store), wanted) == {note: sase_api.NoteRead()}
    update_session_record(coder, own, baseline_event_ids=_event_ids(store, own))
    assert reads(_beads_dir(store), wanted) == {note: sase_api.NoteRead(read=True)}


@pytest.mark.contract
@needs_contributions
def test_only_the_owner_makes_a_note_read(store: Path) -> None:
    from sase.bead.changes.session import change_session_id
    from sase.core.bead_changes_facade import update_session_record

    own = _drafted(store, 3, **_with_task(3))
    before = _event_ids(store, own)
    (note,) = sase_api.update_task_in_store(
        store, own, _changed(launched=True)
    ).note_ids
    beads_dir = _beads_dir(store)

    def step(agent: str, role: Any, **events: list[str]) -> None:
        steps: dict[str, Any] = {
            f"{name}_event_ids": ids for name, ids in events.items()
        }
        update_session_record(change_session_id(agent), own, role=role, **steps)

    def read() -> bool:
        return sase_api.note_reads_in_store(beads_dir, {own: [note]})[note].read

    step("helper", "follower", baseline=before)
    step("helper", "follower", read=[note])
    step("late", "follower", baseline=_event_ids(store, own))
    # Helpers that have it do not make it read before the owner has started.
    assert not read()
    step("idle", "follower", baseline=before)
    step("lead", "owner", baseline=before)
    assert not read()
    # An idle helper does not hold it back either.
    step("lead", "owner", read=[note])
    assert read()


@pytest.mark.parametrize("sase", ["older", "without either"])
def test_an_older_sase_is_asked_the_old_way(
    monkeypatch: pytest.MonkeyPatch, sase: str
) -> None:
    from types import ModuleType, SimpleNamespace

    asked: list[str] = []

    def deliveries(_dir: Path, note_ids: Any) -> dict[str, Any]:
        agent = SimpleNamespace(agent="lead", step="read", read_at=None)
        return {
            note_id: SimpleNamespace(agents=(agent,), started_with=())
            for note_id in note_ids
        }

    def bead_followers(bead_id: str) -> Any:
        asked.append(bead_id)
        return SimpleNamespace(deliveries=deliveries)

    fake = ModuleType("sase.bead.changes.followers")
    if sase == "older":
        fake.bead_followers = bead_followers  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sase.bead.changes.followers", fake)
    if sase == "older":
        found = sase_api.note_reads_in_store(Path(), {"demo-1": ["n1"]})
        assert found == {"n1": sase_api.NoteRead(read=True)} and asked == ["demo-1"]
    else:
        with pytest.raises(SaseApiError):
            sase_api.note_reads_in_store(Path(), {"demo-1": ["n1"]})
    sase_api.contributions_available.cache_clear()
    try:
        # Nor does that sase know what the followers did.
        assert not sase_api.contributions_available()
        assert SaseBeads().followers("gh_o__p", "demo-1") == ()
    finally:
        sase_api.contributions_available.cache_clear()


@pytest.mark.contract
@needs_contributions
def test_the_followers_of_a_bead_are_what_sase_shows(store: Path) -> None:
    from sase.bead.changes.session import change_session_id
    from sase.bead.cli_common import bead_store_mutation
    from sase.bead.model import BeadContribution, ContributionOutcome
    from sase.core.bead_changes_facade import update_session_record
    from sase.core.bead_mutation_facade import record_contribution

    own, other = _drafted(store, 3), _drafted(store, 4)
    helper = f"{own}.cdx"
    for agent, role in (("lead", "owner"), (helper, "follower")):
        update_session_record(
            change_session_id(agent),
            own,
            role=role,  # type: ignore[arg-type]
            baseline_event_ids=_event_ids(store, own),
        )
    with _opener_for(store) as (opener, calls):
        beads = SaseBeads(open_store=opener)
        (row,) = beads.followers("gh_o__p", own)
        # It has no run on this machine, so nobody can wait for it.
        assert (row.name, row.state) == (helper, "unknown")
        assert not row.ended and not row.may_go_on
        with bead_store_mutation(cwd=store, no_push=True) as mutation:
            record_contribution(
                mutation.project.beads_dir,
                own,
                BeadContribution(
                    agent=change_session_id(helper),
                    outcome=ContributionOutcome.DONE,
                    summary="Order by creation date",
                    model="gpt",
                    started_at="2026-12-24T12:00:00-05:00",
                    finished_at="2026-12-24T12:06:00-05:00",
                    refs=("research:202612/demo__cdx.md",),
                    more_refs=2,
                ),
            )
            mutation.commit("contribution")
        (row,) = beads.followers("gh_o__p", own)
        assert row.ended and row.state == "done" and row.name == helper
        assert (row.summary, row.model) == ("Order by creation date", "gpt")
        assert row.refs == ("research:202612/demo__cdx.md",) and row.more_refs == 2
        assert beads.followers("gh_o__p", other) == ()
        assert beads.followers("gh_o__p", "demo-404") == ()
        calls.clear()
        scoped = beads.for_run(sase_api.RunReads())
        assert scoped.followers("gh_o__p", other) == ()
        assert scoped.followers("gh_o__p", other) == ()
        # A run that has read the project's beads does not open the store again.
        assert calls == ["gh_o__p"]


@pytest.mark.contract
@needs_contributions
def test_a_saved_owner_is_nobody_that_follows_its_bead(store: Path) -> None:
    from sase.bead.changes.session import change_session_id
    from sase.bead.cli_common import bead_store_mutation
    from sase.bead.model import BeadContribution, ContributionOutcome
    from sase.core.bead_mutation_facade import record_contribution

    own = _drafted(store, 3)
    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        mutation.project.update(own, status="in_progress", assignee="lead")
        record_contribution(
            mutation.project.beads_dir,
            own,
            BeadContribution(
                agent=change_session_id("lead"), outcome=ContributionOutcome.DONE
            ),
        )
        mutation.commit("contribution")
    with _opener_for(store) as (opener, _calls):
        # Nothing on this machine says that it is the owner.
        assert SaseBeads(open_store=opener).followers("gh_o__p", own) == ()


@pytest.mark.contract
@needs_contributions
def test_followers_that_sase_cannot_list_are_an_error(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.bead.followers as view
    from sase.bead.changes.session import change_session_id
    from sase.core.bead_changes_facade import update_session_record

    own = _drafted(store, 3)
    events = _event_ids(store, own)
    update_session_record(
        change_session_id("helper"), own, role="follower", baseline_event_ids=events
    )

    def broken(*_: Any, **__: Any) -> Any:
        raise OSError("no index")

    monkeypatch.setattr(view, "query_bead_changes", broken)
    with _opener_for(store) as (opener, _calls):
        with pytest.raises(SaseApiError) as excinfo:
            SaseBeads(open_store=opener).followers("gh_o__p", own)
        assert excinfo.value.operation == "bead_followers"
        # Once it owns the bead, nobody follows it, and that is an answer.
        update_session_record(change_session_id("helper"), own, role="owner")
        assert SaseBeads(open_store=opener).followers("gh_o__p", own) == ()


@pytest.mark.contract
@needs_task_updates
def test_a_store_that_cannot_say_who_read_a_note_raises(store: Path) -> None:
    own = _drafted(store, 3, **_with_task(3))
    with _opener_for(store) as (opener, calls):
        beads = SaseBeads(open_store=opener)
        assert beads.note_reads("gh_o__p", {own: ["gone"]}) == {
            "gone": sase_api.NoteRead()
        }
        with pytest.raises(SaseApiError) as excinfo:
            beads.note_reads("gh_o__p", {"nobody-1": ["gone"]})
    assert excinfo.value.operation == "bead_note_reads"
    assert calls == ["gh_o__p", "gh_o__p"]


# --------------------------------------------------------------------------- #
# A leased store: what the bridge writes has to land
# --------------------------------------------------------------------------- #


def _dirty(machine: _Machine) -> str:
    return _run(["git", "status", "--porcelain"], machine.clone).stdout


def _returned(machine: _Machine, bead_id: str) -> None:
    """The lead of a research swarm works on the bead and has recorded its return."""
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(
        cwd=machine.root,
        no_push=True,
        mutation_origin="machine",
        operation_context=machine.context,
    ) as mutation:
        mutation.project.update(bead_id, status="in_progress", assignee="worker")
        mutation.project.record_return(
            bead_id,
            outcome="done",
            summary="Found it",
            verify="Read it",
            evidence=["abc1234"],
        )
        mutation.commit("work on it")
    machine.push()


def _cancels(machine: _Machine) -> SaseBeadCancels:
    return SaseBeadCancels(open_store=machine.open_store)


@pytest.mark.contract
@pytest.mark.parametrize(
    "writer", ["cancel", "close", "assign", "research", "triage", "late links"]
)
def test_every_writer_commits_under_its_lease(
    machines: tuple[_Machine, _Machine], writer: str
) -> None:
    """SASE refuses a machine's commit that does not name the lease it is made under."""
    ours, theirs = machines
    own, other = ours.drafted(1), ours.drafted(2)
    if writer == "research":
        _returned(ours, own)
    before, beads = ours.commits(), ours.beads()
    if writer == "cancel":
        work = _cancels(ours).cancel("demo", own, reason="not needed", seconds=1)
        assert work is not None and not work.remaining
    elif writer == "close":
        beads.close("demo", own, reason="not needed")
    elif writer == "assign":
        beads.assign_in_progress("demo", own, assignee="worker")
    elif writer == "research":
        beads.complete_verified_research(
            "demo",
            own,
            canonical_ref="file:explicit:0123456789abcdef01234567",
            canonical_label="research:202612/ferns/ferns.md",
        )
    elif writer == "triage":
        beads.hand_to_triage("demo", own)
    else:
        late = LateLinks(links=_bob_links("links", other))
        assert beads.add_late_links("demo", own, late).links_added == 1
    assert _dirty(ours) == "" and ours.commits() == before + 1

    theirs.pull()
    assert theirs.commits() == ours.commits()
    if writer == "late links":
        assert own in theirs.links()
        return
    bead = _record(theirs.root, own)
    assert (bead.status, bead.resolution) == {
        "cancel": ("closed", "canceled"),
        "close": ("closed", "canceled"),
        "assign": ("in_progress", None),
        "research": ("closed", "done"),
        "triage": ("ready", None),
    }[writer]


def _leave_uncommitted(machine: _Machine, bead_id: str, **changes: Any) -> None:
    """A cancel whose commit was refused, which is all that the lost context left."""
    from sase.bead.changes.origin import bead_event_origin
    from sase.bead.cli_common import bead_store_mutation

    close = {"reason": "not needed", "resolution": "canceled", "author": "bob-sase"}
    with (
        bead_event_origin("bridge"),
        bead_store_mutation(cwd=machine.root, no_push=True) as mutation,
    ):
        mutation.project.close([bead_id], **(close | changes))
    assert _dirty(machine) == f" M beads/events/streams/{bead_id}.jsonl\n"


def _closes(machine: _Machine, bead_id: str) -> int:
    stream = machine.clone / "beads" / "events" / "streams" / f"{bead_id}.jsonl"
    events = [json.loads(line) for line in stream.read_text().splitlines()]
    return sum(event["operation"] == "issue_closed" for event in events)


def _cancel(machine: _Machine, bead_id: str) -> sase_api.CanceledWork | None:
    return _cancels(machine).cancel("demo", bead_id, reason="not needed", seconds=1)


@pytest.fixture
def commits_fail(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Every commit fails, and a busy sync worker still says that all is pushed."""
    import sase.bead.sync as sync
    import sase.sdd.files as files

    @contextmanager
    def broken() -> Iterator[None]:
        pushed = SimpleNamespace(pushed=True, skipped_no_remote=False)
        with monkeypatch.context() as faults:
            faults.setattr(files, "commit_sdd_store_files", _refuses)
            faults.setattr(sync, "publish_bead_claim", lambda *_: pushed)
            yield

    return broken


@pytest.mark.contract
@pytest.mark.parametrize("moved", [False, True], ids=["current", "behind"])
def test_a_retry_commits_the_cancel_that_was_left_behind(
    machines: tuple[_Machine, _Machine], moved: bool
) -> None:
    ours, theirs = machines
    own = ours.drafted(1)
    _leave_uncommitted(ours, own)
    if moved:
        theirs.pull()
        other = theirs.drafted(2)
    before = ours.commits()
    work = _cancel(ours, own)
    assert work is not None and not work.remaining
    assert _dirty(ours) == "" and _closes(ours, own) == 1
    theirs.pull()
    bead = _record(theirs.root, own)
    assert (bead.status, bead.resolution) == ("closed", "canceled")
    if moved:
        assert _record(ours.root, other).status == "open"
    else:
        assert ours.commits() == before + 1

    # Nothing is left to commit or to push.
    after = ours.commits()
    work = _cancel(ours, own)
    assert work is not None and not work.remaining
    assert ours.commits() == after and _closes(ours, own) == 1


@pytest.mark.contract
def test_a_retry_pushes_a_cancel_that_is_committed_already(
    machines: tuple[_Machine, _Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.bead.sync as sync

    ours, theirs = machines
    own = ours.drafted(1)
    failed = SimpleNamespace(pushed=False, skipped_no_remote=False)
    with monkeypatch.context() as faults:
        faults.setattr(sync, "publish_bead_claim", lambda *_: failed)
        work = _cancel(ours, own)
        assert work is not None and work.remaining
    before = ours.commits()
    work = _cancel(ours, own)
    assert work is not None and not work.remaining
    assert ours.commits() == before and _closes(ours, own) == 1
    theirs.pull()
    assert _record(theirs.root, own).is_closed


@pytest.mark.contract
@pytest.mark.parametrize("left", [False, True], ids=["new", "left behind"])
def test_a_cancel_that_was_not_committed_is_not_over(
    machines: tuple[_Machine, _Machine], commits_fail: Any, left: bool
) -> None:
    ours, theirs = machines
    own = ours.drafted(1)
    if left:
        _leave_uncommitted(ours, own)
    before = ours.commits()
    for _ in range(2):
        with commits_fail():
            work = _cancel(ours, own)
        assert work is not None and work.remaining
        assert ours.commits() == before and _closes(ours, own) == 1
    work = _cancel(ours, own)
    assert work is not None and not work.remaining
    assert ours.commits() == before + 1 and _closes(ours, own) == 1
    theirs.pull()
    assert _record(theirs.root, own).resolution == "canceled"


@pytest.mark.contract
def test_a_retry_leaves_another_close_alone(
    machines: tuple[_Machine, _Machine],
) -> None:
    """An agent's own close is not the bridge's to commit."""
    ours, _ = machines
    own = ours.drafted(1)
    _leave_uncommitted(ours, own, resolution="superseded")
    before = ours.commits()
    assert _cancel(ours, own) is None
    assert ours.commits() == before and _dirty(ours) != ""


# --------------------------------------------------------------------------- #
# Both desks over a real store
# --------------------------------------------------------------------------- #


@dataclass
class _LeasedWorld:
    """A canceled task whose draft nobody claimed, on the first of two machines."""

    world: World
    ours: _Machine
    theirs: _Machine
    bead_id: str

    def tick(self) -> Request:
        """One pass of the canceled tasks and logged runs."""
        self.world.tick(stages=(CANCELS,))
        return self.world.request

    @property
    def note(self) -> dict[str, Any]:
        return self.world.vault.claims[self.bead_id]


def _leased_world(
    machines: tuple[_Machine, _Machine], tmp_path: Path, *, state: str
) -> _LeasedWorld:
    ours, theirs = machines
    world = World(tmp_path)
    world.tick()
    world.vault.add("bob.md", tagged("Water the plants"))
    world.tick()
    if state == "held":
        world.vault.fail_next["claim"] = "lock_busy"
    # The world's stores belong to one project, so this is the store of all of them.
    world.beads, world.sase = ours.beads(), _cancels(ours)  # type: ignore[assignment]
    world.tick()
    bead_id = world.request.bead_id
    assert bead_id is not None and _dirty(ours) == ""
    if state == "held":
        with closing(world.ledger()) as ledger:
            ledger.transition(
                world.request.request_id,
                expect=LedgerState.DRAFTED,
                to=LedgerState.HELD,
                reason="task changed",
            )
    return _LeasedWorld(world, ours, theirs, bead_id)


def _confirm_cancel(leased: _LeasedWorld) -> None:
    """The cancel counts already, and its close was never committed."""
    leased.world.cancel_task()
    request = leased.world.request
    with closing(leased.world.ledger()) as ledger:
        ledger.annotate(
            request.request_id,
            expect=request.state,
            cancel_seen_at=leased.world.now,
            bead_settled=CANCELING,
        )
    _leave_uncommitted(leased.ours, leased.bead_id)


@pytest.mark.contract
@pytest.mark.parametrize("moved", [False, True], ids=["current", "behind"])
def test_a_canceled_draft_is_withdrawn_once_its_close_is_out(
    machines: tuple[_Machine, _Machine], tmp_path: Path, moved: bool
) -> None:
    leased = _leased_world(machines, tmp_path, state="held")
    _confirm_cancel(leased)
    if moved:
        leased.theirs.pull()
        leased.theirs.drafted(2)
    request = leased.tick()
    assert request.withdrawn and request.state is LedgerState.DROPPED
    assert request.bead_settled == "closed"
    assert _dirty(leased.ours) == "" and _closes(leased.ours, leased.bead_id) == 1
    assert _run(["git", "stash", "list"], leased.ours.clone).stdout == ""
    leased.theirs.pull()
    assert _record(leased.theirs.root, leased.bead_id).resolution == "canceled"


@pytest.mark.contract
@pytest.mark.parametrize("left", [False, True], ids=["new", "left behind"])
def test_a_canceled_draft_waits_for_its_commit(
    machines: tuple[_Machine, _Machine], tmp_path: Path, commits_fail: Any, left: bool
) -> None:
    leased = _leased_world(machines, tmp_path, state="held")
    _confirm_cancel(leased)
    if not left:
        _run(["git", "checkout", "-q", "--", "."], leased.ours.clone)
    with commits_fail():
        for _ in range(2):
            request = leased.tick()
            assert not request.is_terminal and request.bead_settled == CANCELING
    assert _dirty(leased.ours) != ""
    assert leased.tick().withdrawn
    assert _dirty(leased.ours) == "" and _closes(leased.ours, leased.bead_id) == 1
    leased.theirs.pull()
    assert _record(leased.theirs.root, leased.bead_id).is_closed


@pytest.mark.contract
@pytest.mark.parametrize("why", ["used", "another edit", "another bead"])
def test_a_draft_that_no_longer_matches_is_left_alone(
    machines: tuple[_Machine, _Machine], tmp_path: Path, why: str
) -> None:
    from sase.bead.cli_common import bead_store_mutation

    leased = _leased_world(machines, tmp_path, state="held")
    other = leased.ours.drafted(2)
    _confirm_cancel(leased)
    with bead_store_mutation(cwd=leased.ours.root, no_push=True) as mutation:
        if why == "used":
            mutation.project.update(leased.bead_id, assignee="worker")
        elif why == "another edit":
            mutation.project.append_note(leased.bead_id, "Mine", author="bryan")
        else:
            mutation.project.append_note(other, "Mine", author="bryan")
    before, dirty = leased.ours.commits(), _dirty(leased.ours)
    request = leased.tick()
    assert not request.is_terminal and request.bead_settled == CANCELING
    assert (leased.ours.commits(), _dirty(leased.ours)) == (before, dirty)


@pytest.mark.contract
def test_only_a_cancel_that_counts_repairs_the_store(
    machines: tuple[_Machine, _Machine], tmp_path: Path
) -> None:
    from bob_sase import preclaim

    leased = _leased_world(machines, tmp_path, state="held")
    _confirm_cancel(leased)
    world, beads = leased.world, leased.ours.beads()
    dirty = _dirty(leased.ours)
    with pytest.raises(SaseApiError, match="bead_show"):
        beads.bead("demo", leased.bead_id, fresh=True)
    with closing(world.ledger()) as ledger, pytest.raises(SaseApiError):
        preclaim.recover(ledger, world.vault, beads, world.request, None)
    assert _dirty(leased.ours) == dirty


@pytest.mark.contract
@pytest.mark.parametrize("left", [False, True], ids=["new", "left behind"])
def test_a_logged_run_is_settled_once_its_close_is_out(
    machines: tuple[_Machine, _Machine], tmp_path: Path, commits_fail: Any, left: bool
) -> None:
    leased = _leased_world(machines, tmp_path, state="claimed")
    request = leased.world.request
    assert request.state is not LedgerState.DRAFTED
    if left:
        _leave_uncommitted(leased.ours, leased.bead_id)
    leased.world.vault.log_run(leased.bead_id)
    with commits_fail():
        for _ in range(2):
            assert leased.tick().bead_settled == CANCELING
            assert "log_settled_at" not in leased.note
    request = leased.tick()
    assert request.state is LedgerState.DROPPED and request.bead_settled == "closed"
    assert leased.note["log_settled_at"]
    assert _dirty(leased.ours) == "" and _closes(leased.ours, leased.bead_id) == 1
    leased.theirs.pull()
    assert _record(leased.theirs.root, leased.bead_id).resolution == "canceled"


@pytest.fixture
def fresh_update_probe() -> Iterator[None]:
    sase_api.task_updates_available.cache_clear()
    yield
    sase_api.task_updates_available.cache_clear()


@pytest.mark.parametrize("sase", ["current", "older", "without the mark"])
def test_the_update_probe_needs_a_sase_that_knows_the_mark(
    monkeypatch: pytest.MonkeyPatch, fresh_update_probe: None, sase: str
) -> None:
    from types import ModuleType

    import sase.task_types as task_types

    def known(spec: Any) -> frozenset[str]:
        marked = {field["name"] for field in spec["fields"] if field.get("mutable")}
        return frozenset(marked if sase == "current" else ())

    name = "mutable_task_type_field_names"
    if sase == "older":
        monkeypatch.delattr(task_types, name, raising=False)
    else:
        monkeypatch.setattr(task_types, name, known, raising=False)
    for module, function in (
        ("sase.bead.changes.origin", "bead_event_origin"),
        ("sase.bead.changes.signals", "publish_changes"),
        ("sase.bead.changes.followers", "bead_followers"),
    ):
        # An older sase can tell who has read a note by this one function alone.
        fake = ModuleType(module)
        setattr(fake, function, lambda *_: None)
        monkeypatch.setitem(sys.modules, module, fake)
    probe = sase_api.task_updates_available
    assert probe() is (sase == "current")
    on = parse_config({"live_updates": {"enabled": True}}, source="test")
    assert sase_api.live_updates_on(on) is (sase == "current")
    assert not sase_api.live_updates_on(parse_config({}, source="test"))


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
    assert "1. [ ] every Monday" in text and "2. [ ] the ferns too" in text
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
    bad = _draft(fields={"request_digest": "XYZ", "mode": "bogus", "generation": "x"})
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


def test_redo_lineage_rejects_bad_targets_and_conflicts() -> None:
    """Cover the redo lineage guards without a real store."""
    from bob_sase.sase_api import (
        _ensure_derives_from_link,
        _verify_derives_from_target,
    )

    with pytest.raises(SaseApiError, match="bead_link"):
        _verify_derives_from_target(SimpleNamespace(), "")
    with pytest.raises(SaseApiError, match="bead_link"):
        _verify_derives_from_target(SimpleNamespace(), "   ")

    class _Missing:
        def show(self, _ref: str) -> Any:
            raise RuntimeError("no such bead")

    with pytest.raises(SaseApiError, match="bead_link"):
        _verify_derives_from_target(_Missing(), "bead:gone")
    with pytest.raises(SaseApiError, match="bead_link"):
        _ensure_derives_from_link(_Missing(), "bead:1", "2", generation="2")

    link = SimpleNamespace(
        relation="derives-from", direction="out", target_ref="bead:other"
    )
    issue = SimpleNamespace(id="bead:1", links=[link])

    class _Conflict:
        def show(self, _ref: str) -> Any:
            return issue

    with pytest.raises(SaseApiError, match="bead_link"):
        _ensure_derives_from_link(_Conflict(), "bead:1", "2", generation="2")


class _LineageProject:
    """Minimal fake BeadProject for redo and previous-run lineage helpers."""

    def __init__(self, issues: dict[str, Any]) -> None:
        self._issues = issues
        self.added: list[tuple[str, str, str, str, str]] = []

    def show(self, ref: str) -> Any:
        if ref not in self._issues:
            raise KeyError(ref)
        return self._issues[ref]

    def add_link(
        self,
        issue_id: str,
        target_ref: str,
        relation: str,
        description: str,
        *,
        origin: str = "manual",
    ) -> None:
        self.added.append((issue_id, target_ref, relation, description, origin))


def _derives_link(target_ref: str, *, origin: str = "derived") -> Any:
    return SimpleNamespace(
        relation="derives-from",
        direction="out",
        target_ref=target_ref,
        origin=origin,
    )


def test_redo_lineage_ignores_research_links_and_keeps_bead_guards() -> None:
    """``_ensure_derives_from_link`` looks only at outgoing ``bead:`` targets."""
    from bob_sase.sase_api import _ensure_derives_from_link

    research = _derives_link("research:202612/report.md", origin="manual")
    right = _derives_link("bead:dev-1", origin="derived")
    wrong = _derives_link("bead:dev-9", origin="derived")

    # Research link alone: writes the redo lineage edge.
    alone = _LineageProject({"dev-2": SimpleNamespace(id="dev-2", links=[research])})
    assert _ensure_derives_from_link(alone, "dev-2", "dev-1", generation="2") is True
    assert alone.added == [
        (
            "dev-2",
            "bead:dev-1",
            "derives-from",
            "generation 2 from requested changes",
            "derived",
        )
    ]

    # Research link beside the right bead link: already satisfied, no mutation.
    beside = _LineageProject(
        {"dev-2": SimpleNamespace(id="dev-2", links=[research, right])}
    )
    assert _ensure_derives_from_link(beside, "dev-2", "dev-1", generation="2") is False
    assert beside.added == []

    # Wrong bead link (alone or beside other links): still refused.
    for links in ([wrong], [research, wrong], [research, right, wrong]):
        conflict = _LineageProject({"dev-2": SimpleNamespace(id="dev-2", links=links)})
        with pytest.raises(SaseApiError, match="bead_link") as excinfo:
            _ensure_derives_from_link(conflict, "dev-2", "dev-1", generation="2")
        assert excinfo.value.code == "bead_link:ValueError"
        assert conflict.added == []


def test_previous_run_link_ignores_research_links_and_respects_bead_links() -> None:
    """``_link_previous_run`` looks only at outgoing ``bead:`` targets."""
    from bob_sase.sase_api import _link_previous_run

    research = _derives_link("research:202612/report.md", origin="manual")
    right = _derives_link("bead:dev-1", origin="derived")
    wrong = _derives_link("bead:dev-9", origin="derived")
    prior = SimpleNamespace(id="dev-1", links=[])

    # Research link alone: writes the previous-run edge.
    alone = _LineageProject(
        {"dev-1": prior, "dev-2": SimpleNamespace(id="dev-2", links=[research])}
    )
    assert _link_previous_run(alone, "dev-2", "dev-1") is True
    assert alone.added == [
        ("dev-2", "bead:dev-1", "derives-from", NEXT_RUN_REASON, "derived")
    ]

    # Research link beside the right bead link: already linked, no mutation.
    beside = _LineageProject(
        {"dev-1": prior, "dev-2": SimpleNamespace(id="dev-2", links=[research, right])}
    )
    assert _link_previous_run(beside, "dev-2", "dev-1") is False
    assert beside.added == []

    # Wrong bead link (alone or beside a research link): still refused (no write).
    for links in ([wrong], [research, wrong]):
        conflict = _LineageProject(
            {"dev-1": prior, "dev-2": SimpleNamespace(id="dev-2", links=links)}
        )
        assert _link_previous_run(conflict, "dev-2", "dev-1") is False
        assert conflict.added == []


def _next_run(store: Path, number: int, previous: str) -> tuple[Any, BeadDraft]:
    """The draft of a run that follows ``previous``, and what the store made of it."""
    digest = request_digest(f"00000000-0000-4000-8000-{number:012d}")
    draft = _draft(
        "Next run",
        external_ref=f"bob:req:{digest}",
        fields=bob_task_fields(
            request_digest=digest, generation=2, previous_run="Outcome: done"
        ),
        derives_from=previous,
        follows=True,
    )
    return draft_in_store(store, draft.external_ref, draft), draft


@pytest.mark.contract
@pytest.mark.parametrize("where", ["this store", "another project"])
def test_the_next_run_links_the_last_one(store: Path, where: str) -> None:
    previous = _drafted(store, 2) if where == "this store" else "other-app-9k"
    result, _ = _next_run(store, 3, previous)
    assert result.created is not None
    assert _links_of(store, result.created.id) == [
        ("derives-from", f"bead:{previous}", NEXT_RUN_REASON, "derived")
    ]


@pytest.mark.contract
def test_the_next_run_does_without_a_last_bead_that_is_gone(store: Path) -> None:
    prefix = _drafted(store, 2).rpartition("-")[0]
    result, _ = _next_run(store, 3, f"{prefix}-zzzz")
    assert result.created is not None and _links_of(store, result.created.id) == []


@pytest.mark.contract
def test_a_retry_of_the_next_run_writes_the_link_that_a_crash_cost(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead.project import BeadProject

    previous = _drafted(store, 2)
    with monkeypatch.context() as fault:
        fault.setattr(BeadProject, "add_link", _refuses)
        result, draft = _next_run(store, 3, previous)
    # A link never costs anybody a launch.
    assert result.created is not None and _links_of(store, result.created.id) == []

    again = draft_in_store(store, draft.external_ref, draft)
    assert again.repaired and again.created is None
    want = [("derives-from", f"bead:{previous}", NEXT_RUN_REASON, "derived")]
    assert _links_of(store, result.created.id) == want
    third = draft_in_store(store, draft.external_ref, draft)
    assert not third.repaired and _links_of(store, result.created.id) == want


def test_tests_never_lease_a_real_store() -> None:
    with pytest.raises(SaseApiError) as excinfo:
        SaseBeads().draft("gh_o__p", REF, None)
    assert excinfo.value.code == "bead_draft:AssertionError"


def test_launch_proc_status_adapter_stays_on_the_safe_path() -> None:
    """The bridge checks the exact launch proc without leaking task data."""
    from bob_sase.sase_api import FakeAdmission, SaseAdmission

    # The real binding stays on the safe path without a store or proc.
    real = SaseAdmission()
    assert real.launch_proc_status("p", "b", "") == "missing"
    assert real.launch_proc_status("p", "b", "no-such-proc-xyz") in (
        "missing",
        "unavailable",
    )

    # An injected failure and an older host without the API stay unavailable.
    def _boom(project: str, bead_id: str, proc_id: str) -> str:
        raise RuntimeError("proc store offline")

    assert (
        SaseAdmission(_launch_proc_status=_boom).launch_proc_status("p", "b", "proc-1")
        == "unavailable"
    )
    # The fake mirrors the four reconciled states for harvest tests.
    fake = FakeAdmission()
    assert fake.launch_proc_status("p", "b", "proc-1") == "missing"
    fake.seed_proc_status("proc-1", "active")
    assert fake.launch_proc_status("p", "b", "proc-1") == "active"
    fake.seed_proc_status("proc-1", "bogus")
    assert fake.launch_proc_status("p", "b", "proc-1") == "unavailable"
    fake.fail_next["launch_proc_status"] = True
    with pytest.raises(SaseApiError):
        fake.launch_proc_status("p", "b", "proc-1")


@pytest.mark.contract
def test_launch_proc_status_reads_real_proc_store_and_handles_older_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real adapter sees active/finished/missing procs and degrades on older sase."""
    from sase.procs import append_proc, update_proc
    from sase.procs.models import Proc

    from bob_sase.sase_api import SaseAdmission

    append_proc(
        Proc(
            proc_id="proc-real-1",
            label="Task launch · bob-cli-1",
            kind="command",
            status="running",
            command=["sase", "bead", "work", "bob-cli-1", "--yes-to-all"],
            cwd="/tmp/leased",
            origin="api",
            created_at="2026-12-19T13:24:41Z",
            log_path="/tmp/procs/proc-real-1.log",
            project="gh_bobs-org__bob-cli",
            tags=["task", "launch"],
        )
    )
    real = SaseAdmission()
    assert (
        real.launch_proc_status("gh_bobs-org__bob-cli", "bob-cli-1", "proc-real-1")
        == "active"
    )
    assert (
        real.launch_proc_status("gh_other__repo", "bob-cli-1", "proc-real-1")
        == "missing"
    )
    assert (
        real.launch_proc_status("gh_bobs-org__bob-cli", "bob-cli-2", "proc-real-1")
        == "missing"
    )

    update_proc("proc-real-1", status="success", exit_code=0)
    assert (
        real.launch_proc_status("gh_bobs-org__bob-cli", "bob-cli-1", "proc-real-1")
        == "finished"
    )

    # Older host without sase.bead.approved_launch.launch_proc_status -> unavailable.
    monkeypatch.setitem(sys.modules, "sase.bead.approved_launch", None)
    assert (
        real.launch_proc_status("gh_bobs-org__bob-cli", "bob-cli-1", "proc-real-1")
        == "unavailable"
    )


# --------------------------------------------------------------------------- #
# Bead follow-through (Drop and revoke) against the installed sase
# --------------------------------------------------------------------------- #


@pytest.mark.contract
@pytest.mark.parametrize("ready", [False, True])
def test_withdrawal_rechecks_the_draft_inside_the_store(
    store: Path, tmp_path: Path, ready: bool
) -> None:
    from bob_sase.ledger import Ledger
    from tests.test_ledger import _reserved

    ledger = Ledger.connect(
        tmp_path / "ledger.db",
        new_request_id=lambda: "00000000-0000-4000-8000-000000000001",
    )
    try:
        request = _reserved(ledger)
    finally:
        ledger.close()
    created = draft_in_store(store, REF, _draft()).created
    assert created
    wrong = replace(request, digest12="0" * 12)
    with pytest.raises(SaseApiError, match="withdrawal_conflict"):
        close_in_store(store, created.id, reason="gone", withdrawal=wrong)
    if ready:
        ready_in_store(store, created.id)
        with pytest.raises(SaseApiError, match="withdrawal_conflict"):
            close_in_store(store, created.id, reason="withdraw", withdrawal=request)
        bead = bead_in_store(store, created.id)
        assert bead and bead.status == "ready"
    else:
        for _ in range(2):
            closed = close_in_store(
                store, created.id, reason="withdraw", withdrawal=request
            )
            assert closed.is_closed and closed.resolution == "canceled"


@pytest.mark.contract
def test_bead_lookup_close_and_ready_in_a_real_store(store: Path) -> None:
    created = draft_in_store(store, REF, _draft()).created
    assert created is not None
    found = bead_in_store(store, created.id)
    assert found is not None
    assert (found.title, found.size, found.status) == (
        "Water the plants",
        "medium",
        "open",
    )
    assert bead_in_store(store, "nope-404") is None
    ready = ready_in_store(store, created.id)
    assert ready.status == "ready"
    # Idempotent: a bead that is no longer open is left as it is.
    assert ready_in_store(store, created.id).status == "ready"
    closed = close_in_store(store, created.id, reason=DROP_CLOSE_REASON)
    assert closed.status == "closed"
    again = close_in_store(store, created.id, reason="another reason")
    assert again.status == "closed"
    assert ready_in_store(store, created.id).status == "closed"
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        issue = mutation.project.show(created.id)
    assert issue.resolution is not None and issue.resolution.value == "canceled"
    assert issue.close_reason == DROP_CLOSE_REASON


@pytest.mark.contract
def test_a_named_bead_comes_with_its_open_blockers(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.bead.store_locator as store_locator

    bug, first, second = (_sase_task(store, name) for name in ("bug", "one", "two"))
    for blocker in (first, second):
        _run([str(SASE_BIN), "bead", "dep", "add", bug, blocker], store)
    close_in_store(store, first, reason="done with it")
    monkeypatch.setattr(
        store_locator, "canonical_beads_dir_for_project", lambda _key: _beads_dir(store)
    )
    with _opener_for(store) as (opener, _calls):
        in_run = SaseBeads(open_store=opener).for_run(sase_api.RunReads())
        for beads in (SaseBeads(open_store=opener), in_run, sase_api.LocalBeads()):
            found = beads.named_bead("gh_o__p", bug)
            assert found is not None
            assert (found.record.id, found.record.issue_type) == (bug, "task")
            assert found.record.task_type == "bug" and found.record.works_on is None
            assert set(found.record.dependencies) == {first, second}
            assert [blocker.id for blocker in found.blockers] == [second]
            assert beads.named_bead("gh_o__p", "nope-404") is None


def test_a_missing_local_store_is_an_error_and_not_a_missing_bead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.bead.store_locator as store_locator

    monkeypatch.setattr(
        store_locator, "canonical_beads_dir_for_project", lambda _key: None
    )
    with pytest.raises(SaseApiError):
        sase_api.LocalBeads().named_bead("gh_o__p", "p-1")


@pytest.mark.parametrize(
    ("stored", "copied"),
    [
        (None, None),
        ({"bead_id": "p-1", "close": "when_done"}, ("p-1", "when_done")),
        (SimpleNamespace(bead_id="p-1", close="never"), ("p-1", "never")),
        # A later sase may know more ways to close. This one leaves the bead open.
        (SimpleNamespace(bead_id="p-1", close="on_accept"), ("p-1", "never")),
        ({"close": "when_done"}, None),
    ],
)
def test_what_a_run_works_on_reads_from_either_shape(
    stored: Any, copied: tuple[str, str] | None
) -> None:
    expected = None if copied is None else sase_api.WorksOn(*copied)
    assert sase_api._works_on(stored) == expected


@pytest.mark.contract
def test_only_a_full_bead_id_has_a_prefix() -> None:
    assert sase_api.bead_prefix("bob-cli-7") == "bob-cli"
    assert sase_api.bead_prefix("sase-25r.1.3") == "sase"
    assert sase_api.bead_prefix("lk") is None


@pytest.mark.contract
def test_the_prefix_of_a_bead_finds_its_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.bead.cross_project as cross_project

    def snapshot(key: str, prefix: str | None, *refs: str) -> Any:
        beads = tmp_path / key
        (beads / "events" / "streams").mkdir(parents=True)
        return cross_project.BeadStoreSnapshot(
            origin=cross_project.BeadStoreOrigin(key, refs[0], tmp_path, beads),
            store_key=key,
            issue_ids=frozenset(),
            issue_prefix=prefix,
            project_refs=frozenset((key, *refs)),
        )

    stores = [
        snapshot("gh_o__one", "one", "one"),
        snapshot("gh_o__two", "tw", "two", "second"),
        snapshot("gh_o__three", "two", "three"),
    ]
    monkeypatch.setattr(
        cross_project, "enabled_project_store_snapshots", lambda: tuple(stores)
    )
    keys = sase_api.bead_project_keys
    assert keys("one-a") == {"gh_o__one"}
    # A store's own prefix, a project's alias, and a prefix nobody has.
    assert keys("tw-a") == {"gh_o__two"} and keys("second-a") == {"gh_o__two"}
    assert keys("nobody-a") == keys("a") == frozenset()
    # Two projects claim this one, so the store that has the bead wins.
    assert keys("two-a") == {"gh_o__two", "gh_o__three"}
    (tmp_path / "gh_o__three/events/streams/two-a.jsonl").write_text("")
    assert keys("two-a") == {"gh_o__three"}

    def broken() -> Any:
        raise OSError("no projects")

    monkeypatch.setattr(cross_project, "enabled_project_store_snapshots", broken)
    with pytest.raises(SaseApiError):
        keys("one-a")


@pytest.mark.contract
def test_sase_beads_follow_through_goes_through_its_store(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.bead.background_store as background_store

    hinted: list[str] = []
    monkeypatch.setattr(
        background_store, "schedule_beads_sidecar_convergence", hinted.append
    )
    created = draft_in_store(store, REF, _draft()).created
    assert created is not None
    with _opener_for(store) as (opener, calls):
        beads = SaseBeads(open_store=opener)
        record = beads.bead("gh_o__p", created.id)
        assert record is not None and record.id == created.id
        assert beads.hand_to_triage("gh_o__p", created.id).status == "ready"
        closed = beads.close("gh_o__p", created.id, reason=DROP_CLOSE_REASON)
        assert closed.status == "closed"
    assert calls == ["gh_o__p"] * 3
    # Each write hints the primary sidecar to converge; the lookup does not.
    assert hinted == ["gh_o__p"] * 2


def test_a_bead_op_failure_is_wrapped_without_its_message() -> None:
    @contextmanager
    def broken(project: str) -> Iterator[Any]:
        raise RuntimeError("Water the plants: secret title")
        yield  # pragma: no cover

    beads = SaseBeads(open_store=broken)
    for call, code in (
        (lambda: beads.bead("p", "b-1"), "bead_show:RuntimeError"),
        (lambda: beads.issues("p"), "bead_list:RuntimeError"),
        (lambda: beads.close("p", "b-1", reason="r"), "bead_close:RuntimeError"),
        (lambda: beads.hand_to_triage("p", "b-1"), "bead_ready:RuntimeError"),
        (
            lambda: beads.assign_in_progress("p", "b-1", assignee="worker"),
            "bead_assign:RuntimeError",
        ),
        (
            lambda: beads.complete_verified_research(
                "p",
                "b-1",
                canonical_ref="file:explicit:ref",
                canonical_label="research:202612/test/test.md",
            ),
            "bead_complete_research:RuntimeError",
        ),
    ):
        with pytest.raises(SaseApiError) as excinfo:
            call()
        assert excinfo.value.code == code
        assert "secret" not in str(excinfo.value)


# --------------------------------------------------------------------------- #
# Launch gates and launch against the installed sase
# --------------------------------------------------------------------------- #


def _spec(gate_id: str = "bob-launch-sase-x7") -> dict[str, Any]:
    member = GateMember("sase-x7", "Bob CLI", "private", "medium")
    return gate_spec(gate_id, [member], command_script=SaseGates().command_script)


@pytest.mark.contract
def test_the_launch_gate_spec_validates_against_the_installed_sase() -> None:
    validate_gate_spec(_spec())
    batch = [GateMember(f"sase-{n}", "Bob CLI", "public", "medium") for n in range(7)]
    gates = SaseGates()
    validate_gate_spec(
        gate_spec(
            "bob-launch-batch-0123456789ab", batch, command_script=gates.command_script
        )
    )


@pytest.mark.contract
def test_a_real_gate_is_created_once_polled_and_cancelled() -> None:
    gates = SaseGates()
    assert gates.state("bob-launch-sase-x7") == "missing"
    assert gates.cancel("bob-launch-sase-x7", reason="test") is False
    first = gates.create(_spec())
    assert first.request_id == "bob-launch-sase-x7"
    # Idempotent by request ID.
    assert gates.create(_spec()) == first
    assert gates.state("bob-launch-sase-x7") == "pending"
    assert gates.cancel("bob-launch-sase-x7", reason="request_left_gate") is True
    assert gates.state("bob-launch-sase-x7") == "cancelled"
    assert gates.cancel("bob-launch-sase-x7", reason="again") is False


@pytest.mark.contract
def test_a_bad_gate_spec_is_wrapped() -> None:
    spec = _spec()
    spec["kind"] = "no-such-kind"
    with pytest.raises(SaseApiError) as excinfo:
        SaseGates().create(spec)
    assert excinfo.value.code.startswith("gate_create:")


@pytest.mark.contract
def test_the_generated_command_runs_gate_command(tmp_path: Path) -> None:
    """The script sase stores runs this Python and prints one JSON line."""
    script = tmp_path / "launch"
    script.write_text(
        SaseGates().command_script(command_body("launch", "bob-launch-sase-x7"))
    )
    script.chmod(0o755)
    proc = subprocess.run(
        [str(script)],
        input="{}",
        capture_output=True,
        text=True,
        env={**os.environ, "SASE_HOME": str(tmp_path / "other-host")},
        check=False,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["status"] == "refused"
    assert "no dispatch ledger" in out["detail"]


@pytest.mark.contract
def test_the_launcher_calls_submit_task_launch_for_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.bead.task_launch as task_launch

    params = inspect.signature(task_launch.submit_task_launch_for_project).parameters
    assert list(params)[:2] == ["project", "bead_id"]
    assert params["origin"].kind is inspect.Parameter.KEYWORD_ONLY
    seen: list[tuple[str, str, str | None]] = []

    def fake(project: str, bead_id: str, **kwargs: Any) -> Any:
        seen.append((project, bead_id, kwargs.get("origin")))
        return SimpleNamespace(proc_id="p-1", status="running")

    monkeypatch.setattr(task_launch, "submit_task_launch_for_project", fake)
    ack = SaseLauncher().submit("gh_o__p", "sase-x7")
    assert ack == LaunchAck(proc_id="p-1", status="running")
    assert seen == [("gh_o__p", "sase-x7", "api")]


def test_tests_never_submit_a_real_launch() -> None:
    with pytest.raises(AssertionError, match="never submit a real task launch"):
        SaseLauncher().submit("gh_o__p", "sase-x7")


def test_bead_record_carries_description_and_in_progress() -> None:
    issue = SimpleNamespace(
        id="x",
        status="in_progress",
        task_type="bob",
        external_ref="r",
        task_type_fields={},
        title="T",
        size="medium",
        description="body [[no]]",
        close_provenance={"host": "athena"},
    )
    rec = BeadRecord.of(issue)
    assert rec.description == "body [[no]]"
    assert rec.in_progress
    assert rec.close_provenance == {"host": "athena"}
    assert rec.closed_done is False
    assert rec.return_record is None


def test_bead_record_reads_a_return_and_a_done_close() -> None:
    from bob_sase.sase_api import BeadReturnFacts

    recorded = SimpleNamespace(
        outcome="done",
        summary="Fixed it",
        verify="Look",
        evidence=("abc1234",),
        no_evidence=None,
    )
    issue = SimpleNamespace(
        id="x",
        status="closed",
        task_type="bob",
        external_ref="r",
        task_type_fields={},
        title="T",
        size="medium",
        description="",
        close_provenance=None,
        resolution="done",
        return_record=recorded,
    )
    rec = BeadRecord.of(issue)
    assert rec.closed_done is True
    assert rec.return_record == BeadReturnFacts(
        outcome="done",
        summary="Fixed it",
        verify="Look",
        evidence=("abc1234",),
    )
    assert rec.return_record.evidence_payload() == ["abc1234"]


def test_bead_record_keeps_return_recorded_by_and_run_when_present() -> None:
    from bob_sase.sase_api import BeadReturnFacts

    recorded = SimpleNamespace(
        outcome="done",
        summary="Fixed it",
        verify="Look",
        evidence=("abc1234",),
        no_evidence=None,
        recorded_by=" rescue ",
        run=" 20261229110000 ",
    )
    issue = SimpleNamespace(
        id="x",
        status="closed",
        task_type="bob",
        external_ref="r",
        task_type_fields={},
        title="T",
        size="medium",
        description="",
        close_provenance=None,
        resolution="done",
        return_record=recorded,
    )
    rec = BeadRecord.of(issue)
    assert rec.return_record == BeadReturnFacts(
        outcome="done",
        summary="Fixed it",
        verify="Look",
        evidence=("abc1234",),
        recorded_by="rescue",
        run="20261229110000",
    )

    blank = SimpleNamespace(
        outcome="done",
        summary="Manual",
        verify="Look",
        evidence=("abc1234",),
        no_evidence=None,
        recorded_by="  ",
        run="",
    )
    rec_blank = BeadRecord.of(
        SimpleNamespace(**{**vars(issue), "return_record": blank})
    )
    assert rec_blank.return_record == BeadReturnFacts(
        outcome="done",
        summary="Manual",
        verify="Look",
        evidence=("abc1234",),
        recorded_by=None,
        run=None,
    )


@pytest.mark.contract
def test_real_sase_return_populates_recorded_by_and_run_for_agent_runs(
    store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead.cli_common import bead_store_mutation

    created = draft_in_store(store, REF, _draft()).created
    assert created is not None

    # Inside a SASE agent run: both recorded_by and run are stored and read back.
    arts = tmp_path / "20261229110000"
    arts.mkdir()
    monkeypatch.setenv("SASE_AGENT_NAME", "rescue")
    monkeypatch.setenv("SASE_AGENT_TIMESTAMP", "20261229110000")
    monkeypatch.setenv("SASE_ARTIFACTS_DIR", str(arts))
    for var in (
        "SASE_CLOSE_RECOVERY_RUN_ID",
        "SASE_CLOSE_RECOVERY_AGENT_NAME",
        "SASE_CLOSE_RECOVERY_ARTIFACTS_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        issue = mutation.project.record_return(
            created.id,
            outcome="done",
            summary="Agent finished it",
            verify="Look",
            evidence=("abc1234",),
        )
        mutation.commit("chore(beads): agent return")
    rec = BeadRecord.of(issue)
    assert rec.return_record is not None
    assert rec.return_record.recorded_by == "rescue"
    assert rec.return_record.run == "20261229110000"

    # Outside a SASE agent run (manual return): run is None.
    monkeypatch.delenv("SASE_AGENT_NAME", raising=False)
    monkeypatch.delenv("SASE_AGENT_TIMESTAMP", raising=False)
    monkeypatch.delenv("SASE_ARTIFACTS_DIR", raising=False)
    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        manual = mutation.project.record_return(
            created.id,
            outcome="done",
            summary="Recorded by hand",
            verify="Look",
            evidence=("abc1234",),
        )
        mutation.commit("chore(beads): manual return")
    manual_rec = BeadRecord.of(manual)
    assert manual_rec.return_record is not None
    assert manual_rec.return_record.recorded_by
    assert manual_rec.return_record.run is None


def test_sase_host_completion_copies_the_sase_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.agent.host_completion as host_completion

    from bob_sase.sase_api import HostCompletionRecord, SaseHostCompletion

    record = host_completion.HostCompletion(
        verdict="settled",
        outcome="completed",
        commits=("abc1234",),
        artifacts=("done.json",),
        host="athena",
        model="opus",
        launched_at="2026-12-14T18:33:00+00:00",
        ended_at=1_766_000_000.0,
        latest_turn="sase-x",
        recovery="pending",
    )
    monkeypatch.setattr(host_completion, "lookup", lambda name: record)
    found = SaseHostCompletion().lookup("bob-cli-1")
    assert found == HostCompletionRecord(
        verdict="settled",
        outcome="completed",
        commits=("abc1234",),
        artifacts=("done.json",),
        host="athena",
        model="opus",
        launched_at="2026-12-14T18:33:00+00:00",
        ended_at=1_766_000_000.0,
        latest_turn="sase-x",
        recovery="pending",
    )


def test_sase_host_completion_rejects_an_untyped_settled_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.agent.host_completion as host_completion

    from bob_sase.sase_api import HostCompletionRecord, SaseHostCompletion

    monkeypatch.setattr(
        host_completion, "lookup", lambda name: SimpleNamespace(verdict="settled")
    )
    assert SaseHostCompletion().lookup("bob-cli-1") == HostCompletionRecord(
        verdict="unknown"
    )


def test_sase_host_completion_unknown_on_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.agent.host_completion as host_completion

    from bob_sase.sase_api import HostCompletionRecord, SaseHostCompletion

    def boom(name: str) -> Any:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(host_completion, "lookup", boom)
    assert SaseHostCompletion().lookup("bob-cli-1") == HostCompletionRecord(
        verdict="unknown"
    )


def test_copy_host_completion_reads_pending_gate_fields() -> None:
    from bob_sase.sase_api import HostCompletionRecord, _copy_host_completion

    class New:
        verdict = "needs_you"
        waiting = True
        pending_gate_id = "g-1"
        pending_notification_id = "n-bob-1"
        pending_gate_kind = "question"
        recovery = "active"

    found = _copy_host_completion(New(), New)
    assert found == HostCompletionRecord(
        verdict="needs_you",
        waiting=True,
        pending_gate_id="g-1",
        pending_notification_id="n-bob-1",
        pending_gate_kind="question",
        recovery="active",
    )


def test_copy_host_completion_tolerates_older_sase_without_pending_fields() -> None:
    from bob_sase.sase_api import HostCompletionRecord, _copy_host_completion

    class Old:
        verdict = "settled"
        waiting = False

    found = _copy_host_completion(Old(), Old)
    assert found == HostCompletionRecord(verdict="settled")
    assert found.pending_gate_id is None
    assert found.pending_notification_id is None
    assert found.pending_gate_kind is None
    assert found.recovery is None


def test_named_agent_waiting_sees_pending_question_json(tmp_path: Path) -> None:
    from bob_sase.sase_api import (
        PENDING_GATE_FILE,
        PENDING_QUESTION_FILE,
        WAITING_FILE,
        NamedAgentRecord,
    )

    record = NamedAgentRecord(
        name="x",
        artifacts_dir=tmp_path,
        is_done=False,
        outcome=None,
        is_live=True,
    )
    assert record.waiting is False
    (tmp_path / WAITING_FILE).write_text("{}", encoding="utf-8")
    assert record.waiting is True
    assert record.has_wait_marker is True
    assert record.has_pending_gate is False
    (tmp_path / WAITING_FILE).unlink()
    (tmp_path / PENDING_QUESTION_FILE).write_text("{}", encoding="utf-8")
    assert record.has_pending_question is True
    assert record.has_pending_gate is True
    (tmp_path / PENDING_QUESTION_FILE).unlink()
    (tmp_path / PENDING_GATE_FILE).write_text("", encoding="utf-8")
    assert record.has_pending_gate is True
    assert record.has_wait_marker is False


@pytest.mark.parametrize(
    ("marker", "pending_gate"),
    [
        ("waiting.json", False),
        ("pending_question.json", True),
        (".sase_gate_pending", True),
    ],
)
def test_sase_agents_lookup_separates_wait_and_human_markers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    marker: str,
    pending_gate: bool,
) -> None:
    import sase.agent.names._lookup_named as named

    artifacts = tmp_path / marker.replace(".", "_")
    artifacts.mkdir()
    (artifacts / marker).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        named,
        "find_named_agent",
        lambda name, **kwargs: SimpleNamespace(
            name=name,
            artifacts_dir=str(artifacts),
            is_done=False,
            outcome=None,
        ),
    )
    monkeypatch.setattr("bob_sase.sase_api._process_alive", lambda artifacts: True)

    lookup = SaseAgents().lookup("worker")
    assert lookup.pending_gate is pending_gate
    assert lookup.waiting is True
    assert lookup.agent is not None
    assert lookup.agent.has_wait_marker is (marker == "waiting.json")


def test_sase_agents_lookup_includes_dead(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sase.agent.names._lookup_named as named

    seen: list[bool] = []

    def fake(name: str, *, include_dead: bool = False, **kwargs: Any) -> Any:
        seen.append(include_dead)
        return SimpleNamespace(
            name=name,
            artifacts_dir=str(tmp_path),
            is_done=True,
            outcome="DONE",
        )

    monkeypatch.setattr(named, "find_named_agent", fake)
    monkeypatch.setattr("bob_sase.sase_api._process_alive", lambda artifacts: False)
    lookup = SaseAgents().lookup("bob-cli-1")
    assert seen == [True]
    assert lookup.agent is not None
    assert lookup.agent.is_done
    assert lookup.live_count == 0


def test_sase_agents_lookup_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    import sase.agent.names._lookup_named as named

    def fail(name: str, *, include_dead: bool = False, **kwargs: Any) -> Any:
        raise named.AgentNamedLookupUnavailable(
            availability="unavailable", source="test", diagnostic=None
        )

    monkeypatch.setattr(named, "find_named_agent", fail)
    assert SaseAgents().lookup("x").unavailable is True


def test_sase_agents_lookup_on_a_sase_without_it_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An older sase (no indexed named lookup) degrades to "write nothing".
    monkeypatch.setitem(sys.modules, "sase.agent.names._lookup_named", None)
    assert SaseAgents().lookup("x").unavailable is True


def test_sase_notifier_posts_with_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    seen_kwargs: list[Any] = []

    def fake_upsert(n: Any, **kwargs: Any) -> Any:
        seen.append(n)
        seen_kwargs.append(kwargs)
        return None

    monkeypatch.setattr("sase.notifications.store.upsert_notification", fake_upsert)
    SaseNotifier().notify(key="k", title="t", notes=("n",), icon="🚨")
    assert seen[0].sender == NOTIFY_SENDER
    assert seen[0].dedup_key == "k"
    assert seen[0].icon == "🚨"
    assert seen[0].notes == ["t", "n"]
    # The Rust store refuses a dedup_key without a safe plus-one note.
    assert seen_kwargs[0].get("plus_one_note") == "t"


def test_gate_presentation_reads_title_and_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {"presentation": {"title": "Launch x?", "notes": ["Water", "→ bob 🔒"]}}
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "sase.notification_gates.paths.bundle_paths",
        lambda kind, rid: SimpleNamespace(request=request),
    )
    assert SaseGates().presentation("bob-launch-x") == (
        "Launch x?",
        "Water",
        "→ bob 🔒",
    )


def test_bead_record_reads_optional_assignee() -> None:
    issue = SimpleNamespace(
        id="bob-cli-1",
        status="in_progress",
        task_type="bob",
        external_ref=REF,
        task_type_fields={"mode": "research"},
        assignee="research.bob_cli_1.final",
    )
    record = BeadRecord.of(issue)
    assert record.assignee == "research.bob_cli_1.final"

    unassigned = SimpleNamespace(
        id="bob-cli-2",
        status="open",
        task_type="bob",
        external_ref=REF,
        task_type_fields={},
        assignee="  ",
    )
    assert BeadRecord.of(unassigned).assignee is None


def test_sase_research_clan_adapts_host_completion_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.agent.host_completion as hc

    from bob_sase.sase_api import (
        FakeResearchClan,
        HostCompletionRecord,
        ResearchReportFacts,
        SaseHostCompletion,
        SaseResearchClan,
    )

    lead = hc.HostCompletion(
        verdict="unknown",
        waiting=True,
        host="athena",
        model="opus",
        launched_at="20261217120000",
    )
    cdx = hc.HostCompletion(verdict="running", host="athena", model="gpt-5")
    report = hc.ResearchReportRecord(
        artifact_id="abc123",
        ref="file:explicit:abc123",
        label="research:202612/topic/topic.md",
        agent_name="research.bob_cli_1.final",
        source_path="/tmp/topic.md",
    )
    clan_status = hc.ResearchClanStatus(
        clan="research.bob_cli_1",
        lead_name="research.bob_cli_1.final",
        lead=lead,
        linker_name="research.bob_cli_1.linker",
        linker=hc.HostCompletion(verdict="settled", outcome="completed"),
        researchers={"research.bob_cli_1.cdx": cdx},
        canonical_report=report,
    )
    monkeypatch.setattr(hc, "lookup", lambda name: lead)
    monkeypatch.setattr(hc, "lookup_research_clan", lambda clan: clan_status)
    monkeypatch.setattr(hc, "lookup_research_report", lambda agent: (report,))

    host_record = SaseHostCompletion().lookup("research.bob_cli_1.final")
    assert host_record is not None
    assert host_record.verdict == "unknown"
    assert host_record.waiting is True

    adapter = SaseResearchClan()
    adapted = adapter.lookup_clan("research.bob_cli_1")
    assert adapted is not None
    assert adapted.clan == "research.bob_cli_1"
    assert adapted.lead_name == "research.bob_cli_1.final"
    assert adapted.lead is not None and adapted.lead.waiting is True
    assert adapted.linker_name == "research.bob_cli_1.linker"
    assert adapted.linker is not None and adapted.linker.verdict == "settled"
    assert adapted.researchers["research.bob_cli_1.cdx"].verdict == "running"
    assert adapted.canonical_report == ResearchReportFacts(
        artifact_id="abc123",
        ref="file:explicit:abc123",
        label="research:202612/topic/topic.md",
        agent_name="research.bob_cli_1.final",
        source_path="/tmp/topic.md",
    )
    assert adapter.lookup_report("research.bob_cli_1.final") == (
        adapted.canonical_report,
    )

    # None miss passes through cleanly.
    monkeypatch.setattr(hc, "lookup_research_clan", lambda clan: None)
    assert adapter.lookup_clan("research.missing") is None

    # Untyped / broken payloads degrade to unknown without raising.
    monkeypatch.setattr(hc, "lookup_research_clan", lambda clan: {"not": "typed"})
    degraded = adapter.lookup_clan("research.broken")
    assert degraded is not None and degraded.lead is not None
    assert degraded.lead.verdict == "unknown"

    monkeypatch.setattr(
        hc,
        "lookup_research_clan",
        lambda clan: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    errored = adapter.lookup_clan("research.boom")
    assert errored is not None and errored.lead is not None
    assert errored.lead.verdict == "unknown"

    monkeypatch.setattr(
        hc,
        "lookup_research_report",
        lambda agent: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert adapter.lookup_report("research.boom.final") == ()

    # FakeResearchClan helpers round-trip cleanly.
    fake = FakeResearchClan()
    seeded = fake.seed_clan(
        "research.x",
        lead=HostCompletionRecord(verdict="settled"),
        canonical_report=ResearchReportFacts(
            artifact_id="id1",
            ref="file:explicit:id1",
            label="research:202612/x/x.md",
            agent_name="research.x.final",
        ),
    )
    assert fake.lookup_clan("research.x") == seeded
    fake.seed_report("research.x.final", seeded.canonical_report)  # type: ignore[arg-type]
    assert len(fake.lookup_report("research.x.final")) == 1
    fake.miss("research.x")
    assert fake.lookup_clan("research.x") is None
    fake.unavailable = True
    unavail = fake.lookup_clan("research.x")
    assert unavail is not None and unavail.lead is not None
    assert unavail.lead.verdict == "unknown"
    assert fake.lookup_report("research.x.final") == ()


def test_sase_research_clan_without_module_degrades_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bob_sase.sase_api import SaseResearchClan

    monkeypatch.setitem(sys.modules, "sase.agent.host_completion", None)
    adapter = SaseResearchClan()
    assert adapter.lookup_clan("research.x") is None
    assert adapter.lookup_report("research.x.final") == ()


@pytest.mark.contract
def test_bind_turn_bead_uses_sase_and_redacts_conflicts(tmp_path: Path) -> None:
    meta = tmp_path / "agent_meta.json"
    with pytest.raises(SaseApiError) as missing:
        sase_api.bind_turn_bead(tmp_path, "bob-1", env={})
    assert missing.value.code == "bind_turn_bead:BeadBindingError"

    meta.write_text('{"name": "worker"}')
    assert sase_api.bind_turn_bead(tmp_path, "bob-1", env={})
    bound = json.loads(meta.read_text())
    assert (bound["name"], bound["bead_id"]) == ("worker", "bob-1")
    if sase_api.bead_cancel_available():
        # What a cancel of the bead goes by to find this agent.
        assert bound["launch_bead_id"] == "bob-1"
    assert not sase_api.bind_turn_bead(tmp_path, "bob-1", env={})
    with pytest.raises(sase_api.TurnBeadConflictError) as conflict:
        sase_api.bind_turn_bead(tmp_path, "bob-2", env={})
    assert "bob-1" not in str(conflict.value)
    assert json.loads(meta.read_text())["bead_id"] == "bob-1"


def test_missing_binding_api_is_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sase.agent.bead_binding", None)
    with pytest.raises(SaseApiError, match="bind_turn_bead"):
        sase_api.bind_turn_bead(Path("."), "bob-1", env={})


@pytest.mark.contract
def test_attach_and_complete_verified_research(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead.cli_common import bead_store_mutation

    draft = _draft(
        fields=bob_task_fields(request_digest=DIGEST, generation=1, mode="research")
    )
    created = draft_in_store(store, REF, draft).created
    assert created is not None
    hinted: list[str] = []
    published: list[str] = []
    monkeypatch.setattr(sase_api, "_schedule_convergence", hinted.append)

    def publish(directory: Path, bead_id: str) -> tuple[bool, type[str]]:
        assert directory == _beads_dir(store)
        published.append(bead_id)
        return True, str

    monkeypatch.setattr(sase_api, "_publish", publish)
    project, worker = "gh_o__p", "research.test.final"
    report = "file:explicit:111111111111111111111111"
    label = "research:202612/test/test.md"
    original = [
        "file:explicit:222222222222222222222222",
        "research:202612/test/test__final.md",
    ]
    with _opener_for(store) as (opener, _):
        beads = SaseBeads(open_store=opener)

        def complete(ref: str = report, name: str = label) -> BeadRecord:
            return beads.complete_verified_research(
                project, created.id, canonical_ref=ref, canonical_label=name
            )

        with pytest.raises(SaseApiError):
            complete()
        with pytest.raises(SaseApiError):
            beads.assign_in_progress(project, created.id, assignee=" ")
        assigned = beads.assign_in_progress(project, created.id, assignee=worker)
        assert assigned.in_progress and assigned.assignee == worker
        assert (
            beads.assign_in_progress(project, created.id, assignee=worker) == assigned
        )
        with pytest.raises(SaseApiError):
            beads.assign_in_progress(project, created.id, assignee="other")
        with pytest.raises(SaseApiError):
            complete()  # No lead return yet.
        assert published == [created.id]
        with bead_store_mutation(cwd=store, no_push=True) as mutation:
            mutation.project.record_return(
                created.id,
                outcome="done",
                summary="Lead summary",
                verify="Lead checks",
                evidence=original,
            )
            mutation.commit("chore(beads): record lead return")
        with pytest.raises(SaseApiError):
            complete(ref="not-an-artifact")
        with pytest.raises(SaseApiError):
            complete(name=original[1])
        closed = complete()
        assert closed.closed_done and closed.resolution == "done"
        assert closed.return_record is not None
        assert closed.return_record == sase_api.BeadReturnFacts(
            outcome="done",
            summary="Lead summary",
            verify="Lead checks",
            evidence=(*original, report, label),
            recorded_by=closed.return_record.recorded_by,
            run=closed.return_record.run,
        )
        assert closed.return_record.recorded_by
        assert beads.bead(project, created.id) == closed
        with pytest.raises(SaseApiError):
            complete()
        with pytest.raises(SaseApiError):
            beads.assign_in_progress(project, created.id, assignee=worker)
        assert published == [created.id, created.id]
        assert hinted == [project] * 3


# --------------------------------------------------------------------------- #
# The answer a question bead requires
# --------------------------------------------------------------------------- #

ANSWER_DIGEST = "sha256:" + "0123456789abcdef" * 4


@pytest.fixture
def answers_required() -> None:
    from sase.bead.model import Issue

    if not hasattr(Issue, "close_requires_answer"):
        pytest.skip("this sase cannot require an answer")


def _question(store: Path, **fields: Any) -> BeadRecord:
    stored = bob_task_fields(
        request_digest=DIGEST, generation=1, question=True, **fields
    )
    created = draft_in_store(store, REF, _draft(fields=stored)).created
    assert created is not None
    return created


def _record_return(store: Path, bead_id: str, **changes: Any) -> None:
    from sase.bead.cli_common import bead_store_mutation

    values = {
        "outcome": "done",
        "summary": "Answered in Bob",
        "verify": "Read it",
        "no_evidence": "The answer is on the Bob task",
        **changes,
    }
    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        mutation.project.record_return(bead_id, **values)
        mutation.commit("chore(beads): record return")


def _close_cli(store: Path, bead_id: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SASE_BIN), "bead", "close", bead_id, "--note", "Checked"],
        cwd=store,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=120,
    )


@pytest.mark.contract
def test_a_question_bead_closes_only_once_it_is_answered(
    store: Path, answers_required: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real ``sase bead close`` around the real ``sase bead return``."""
    bead = _question(store)
    assert bead.requires_answer
    _record_return(store, bead.id)
    refused = _close_cli(store, bead.id)
    assert refused.returncode == 2
    assert f"cannot done-close {bead.id} without an answer" in refused.stderr
    assert bead_in_store(store, bead.id).held_for_answer

    bob = SimpleNamespace(
        show_agent=lambda stem: SimpleNamespace(bead=stem, task="[[bob#^pair]]"),
        answer_question=lambda **_kw: SimpleNamespace(
            question=SimpleNamespace(digest=ANSWER_DIGEST)
        ),
    )
    monkeypatch.chdir(store)
    answer_bead(bead.id, "Port 7.", bob=bob, sase=SaseClient(str(SASE_BIN)))
    accepted = _close_cli(store, bead.id)
    assert accepted.returncode == 0, accepted.stderr
    closed = bead_in_store(store, bead.id)
    assert closed.closed_done
    assert closed.return_record.answer_digest == ANSWER_DIGEST


@pytest.mark.contract
@pytest.mark.parametrize("outcome", ["partial", "declined"])
def test_a_question_bead_closes_when_no_answer_was_found(
    store: Path, answers_required: None, outcome: str
) -> None:
    bead = _question(store)
    _record_return(store, bead.id, outcome=outcome)
    assert _close_cli(store, bead.id).returncode == 0
    assert bead_in_store(store, bead.id).closed_done


@pytest.mark.contract
def test_a_delegated_close_waits_for_the_answer(
    store: Path, answers_required: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead.cli_common import bead_store_mutation
    from sase.bead.model import IssueType
    from sase.task_types import fields as task_type_fields

    for stamp in ("close_on_delegated_child", "close_requires_return"):
        monkeypatch.setattr(
            task_type_fields, f"{stamp}_for_slug", lambda slug: slug == "bob"
        )
    bead = _question(store, mode="plan")

    def land_child() -> Any:
        with bead_store_mutation(cwd=store, no_push=True) as mutation:
            child = mutation.project.create(
                "Child epic",
                IssueType.PLAN,
                parent_id=bead.id,
                creation_reason="Delegated work",
            )
            mutation.project.close([child.id])
            mutation.commit("chore(beads): land child")
            return mutation.project.show(bead.id)

    _record_return(store, bead.id)
    withheld = land_child()
    assert not BeadRecord.of(withheld).is_closed
    assert "Delegated close withheld" in withheld.notes[-1].text
    assert "requires an answer" in withheld.notes[-1].text

    _record_return(store, bead.id, answer_digest=ANSWER_DIGEST)
    assert BeadRecord.of(land_child()).closed_done


@pytest.mark.contract
def test_verified_research_never_closes_an_unanswered_question(
    store: Path, answers_required: None
) -> None:
    bead = _question(store, mode="research")
    sase_api.assign_in_progress_in_store(store, bead.id, assignee="lead")
    report = {
        "canonical_ref": "file:explicit:111111111111111111111111",
        "canonical_label": "research:202612/test/test.md",
    }
    _record_return(store, bead.id)
    held = sase_api.complete_verified_research_in_store(store, bead.id, **report)
    assert held.held_for_answer and held.in_progress
    assert held.return_record.evidence == tuple(report.values())

    _record_return(store, bead.id, answer_digest=ANSWER_DIGEST)
    closed = sase_api.complete_verified_research_in_store(store, bead.id, **report)
    assert closed.closed_done
    # Harvest's own return keeps the worker's receipt.
    assert closed.return_record.answer_digest == ANSWER_DIGEST


@pytest.mark.contract
def test_only_new_question_beads_on_a_sase_with_the_requirement_are_stamped(
    store: Path, answers_required: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead.model import Issue

    with monkeypatch.context() as older:
        older.delattr(Issue, "close_requires_answer")
        bead = _question(store)
    assert not bead.requires_answer

    stored = bob_task_fields(request_digest=DIGEST, generation=1, question=True)
    again = draft_in_store(store, REF, _draft(fields=stored))
    assert again.created is None
    assert [match.requires_answer for match in again.matches] == [False]

    other = REF[:-1] + ("0" if REF[-1] != "0" else "1")
    plain = draft_in_store(store, other, _draft(external_ref=other)).created
    assert plain is not None and not plain.requires_answer


@pytest.mark.parametrize(
    ("changes", "returned", "held"),
    [
        ({}, {}, True),
        ({"requires_answer": False}, {}, False),
        ({"status": "closed"}, {}, False),
        ({}, {"answer_digest": ANSWER_DIGEST}, False),
        ({}, {"outcome": "partial"}, False),
        ({"return_record": None}, {}, False),
    ],
)
def test_a_bead_is_held_only_by_a_missing_answer(
    changes: dict[str, Any], returned: dict[str, Any], held: bool
) -> None:
    values: dict[str, Any] = {
        "id": "x",
        "status": "in_progress",
        "task_type": "bob",
        "external_ref": "r",
        "requires_answer": True,
        "return_record": sase_api.BeadReturnFacts(**{"outcome": "done", **returned}),
        **changes,
    }
    record = BeadRecord(**values)
    assert record.held_for_answer is held
    assert record.finished is (held or record.closed_done)


@pytest.mark.contract
def test_assignment_refuses_conflicting_open_owner_and_declined_return(
    store: Path,
) -> None:
    from sase.bead.cli_common import bead_store_mutation

    created = draft_in_store(store, REF, _draft()).created
    assert created is not None
    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        mutation.project.update(created.id, assignee="owner")
        mutation.commit("chore(beads): reserve for owner")
    with pytest.raises(SaseApiError):
        sase_api.assign_in_progress_in_store(store, created.id, assignee="other")
    sase_api.assign_in_progress_in_store(store, created.id, assignee="owner")
    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        mutation.project.record_return(
            created.id,
            outcome="declined",
            summary="Declined",
            verify="No work",
            no_evidence="declined",
        )
        mutation.commit("chore(beads): decline")
    with pytest.raises(SaseApiError):
        sase_api.complete_verified_research_in_store(
            store,
            created.id,
            canonical_ref="file:explicit:ref",
            canonical_label="research:202612/test/test.md",
        )
    assert bead_in_store(store, created.id).in_progress


def test_fake_beads_replays_assignment_and_preserves_partial_linker_evidence() -> None:
    from fakes.fake_beads import FakeBeads

    beads = FakeBeads()
    draft = beads.draft("p", REF, _draft()).created
    assert draft is not None
    assigned = beads.assign_in_progress("p", draft.id, assignee="lead")
    assert beads.assign_in_progress("p", draft.id, assignee="lead") == assigned
    with pytest.raises(SaseApiError):
        beads.assign_in_progress("p", draft.id, assignee="other")
    report = "file:explicit:111111111111111111111111"
    label = "research:202612/test/test.md"
    beads.get(draft.id).return_record = sase_api.BeadReturnFacts(
        "done", "summary", "checks", ("abc1234", report)
    )
    closed = beads.complete_verified_research(
        "p", draft.id, canonical_ref=report, canonical_label=label
    )
    assert closed.closed_done
    assert closed.return_record == sase_api.BeadReturnFacts(
        "done", "summary", "checks", ("abc1234", report, label)
    )


# --------------------------------------------------------------------------- #
# sase block analysis
# --------------------------------------------------------------------------- #

_TARGETS = [
    {
        "key": "gh_acme__widget",
        "name": "widget",
        "aliases": ["wid"],
        "workflow_type": "github",
        "state": "enabled",
        "workspace_dir": None,
    }
]


def _fake_sase_analysis(**changes: Any) -> SimpleNamespace:
    """A ``SaseBlockAnalysis`` look-alike so no sase type leaks into the tests."""
    span = SimpleNamespace(start=SimpleNamespace(line=3, character=0))
    dispatch = SimpleNamespace(delivery_kind="research", output_stores=("research",))
    values: dict[str, Any] = {
        "project_refs": (
            SimpleNamespace(
                form="plus_tag",
                name="widget",
                workflow=None,
                target="widget",
                leading=True,
                nested=False,
                identity="gh_acme__widget",
                resolved=True,
                disabled=False,
                ambiguous=False,
            ),
        ),
        "macros": (
            SimpleNamespace(
                name="research_swarm",
                nested=False,
                is_open=False,
                is_worker=False,
                is_planning_marker=False,
                is_dispatch=True,
                plan_requested=False,
                linker_requested=True,
                sets_model=False,
                prompt_omitted=False,
                resolved_name="research_swarm",
                tags=("research",),
                task_dispatch=dispatch,
                args=(SimpleNamespace(name="plan", value="v1", unresolved=True),),
                framing=SimpleNamespace(text="v2"),
            ),
            SimpleNamespace(
                name="plan",
                nested=True,
                is_open=True,
                is_worker=False,
                is_planning_marker=True,
                is_dispatch=False,
                plan_requested=True,
                linker_requested=None,
                sets_model=False,
                prompt_omitted=True,
                resolved_name=None,
                tags=(),
                task_dispatch=None,
                args=(),
                framing=None,
            ),
        ),
        "directives": (
            SimpleNamespace(
                raw_name="m",
                canonical_name="model",
                nested=False,
                is_open=False,
                is_identity=False,
                sets_model=True,
                args=(SimpleNamespace(name=None, value="v3", unresolved=False),),
            ),
            SimpleNamespace(
                raw_name="id",
                canonical_name="id",
                nested=False,
                is_open=False,
                is_identity=True,
                sets_model=False,
                args=(),
            ),
        ),
        "has_command_substitution": True,
        "diagnostics": (
            SimpleNamespace(
                code="unknown_macro", severity="warning", message="m1", range=span
            ),
            SimpleNamespace(
                code="syntax_error", severity="error", message="m2", range=span
            ),
        ),
        "sets_model": True,
        "plan_requested": True,
        "linker_requested": None,
        "output_stores": ("beads", "agents", "research", "plans"),
        "explicit_project_identity": "gh_acme__widget",
    }
    values.update(changes)
    return SimpleNamespace(**values)


def test_copy_analysis_flattens_every_sase_type() -> None:
    facts = sase_api._copy_analysis(_fake_sase_analysis())
    assert facts.has_command_substitution is True
    assert facts.sets_model is True
    assert facts.output_stores == ("beads", "agents", "research", "plans")
    assert facts.plan_requested is True and facts.linker_requested is None
    assert facts.has_unresolved_controls is True
    assert facts.explicit_project_identity == "gh_acme__widget"
    (ref,) = facts.project_refs
    assert (ref.form, ref.name, ref.target, ref.workflow) == (
        "plus_tag",
        "widget",
        "widget",
        None,
    )
    assert ref.leading and not ref.nested and ref.resolved
    assert not ref.disabled and not ref.ambiguous
    swarm, plan = facts.macros
    assert swarm.is_dispatch and swarm.linker_requested is True
    assert swarm.task_dispatch == sase_api.SaseBlockTaskDispatchFacts(
        delivery_kind="research", output_stores=("research",)
    )
    assert swarm.tags == ("research",) and swarm.resolved_name == "research_swarm"
    assert plan.is_planning_marker and plan.nested and plan.is_open
    assert plan.prompt_omitted and plan.task_dispatch is None
    assert swarm.args == (sase_api.SaseBlockArgFacts("plan", "v1", True),)
    assert swarm.framing == "v2" and plan.args == () and plan.framing is None
    assert facts.dispatch_macros == (swarm,)
    assert facts.planning_markers == (plan,)
    assert facts.worker_macros == ()
    model, ident = facts.directives
    assert model.args == (sase_api.SaseBlockArgFacts(None, "v3"),) and ident.args == ()
    assert model.sets_model and not model.is_identity
    assert facts.identity_directives == (ident,)
    warning, error = facts.diagnostics
    assert (warning.is_error, error.is_error) == (False, True)
    assert error.line == 3 and error.code == "syntax_error"
    assert facts.errors == (error,)
    assert facts.has_errors is True
    assert facts.top_level_project_refs == (ref,)


def test_facts_never_repr_keys_or_diagnostic_text() -> None:
    facts = sase_api._copy_analysis(_fake_sase_analysis())
    shown = repr(facts)
    assert "gh_acme__widget" not in shown
    assert "m1" not in shown and "m2" not in shown
    # What a call was given is block text, too.
    assert not any(value in shown for value in ("v1", "v2", "v3"))
    assert "gh_acme__widget" not in repr(facts.project_refs[0])


def test_default_facts_describe_a_plain_direct_block() -> None:
    facts = sase_api.SaseBlockAnalysisFacts()
    assert facts.output_stores == ("beads", "agents", "primary")
    assert facts.plan_requested is False and facts.linker_requested is False
    assert not facts.has_unresolved_controls and not facts.has_errors
    assert facts.explicit_project_identity is None


def test_impl_calls_the_analyzer_with_every_argument(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.macro.sase_block as module

    seen: dict[str, Any] = {}

    def fake(text: str, **kwargs: Any) -> SimpleNamespace:
        seen.update(kwargs, text=text)
        return _fake_sase_analysis()

    monkeypatch.setattr(module, "analyze_sase_block", fake)
    facts = sase_api.SaseBlockAnalyzerImpl().analyze(
        "+widget\n",
        project="gh_acme__widget",
        include_macros=False,
        project_targets=_TARGETS,
        macros=[],
    )
    assert facts.macros
    assert seen == {
        "text": "+widget\n",
        "project": "gh_acme__widget",
        "include_macros": False,
        "project_targets": _TARGETS,
        "macros": [],
    }


def test_impl_without_the_module_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "sase.macro.sase_block", None)
    with pytest.raises(sase_api.SaseBlockAnalyzerUnavailableError) as excinfo:
        sase_api.SaseBlockAnalyzerImpl().analyze("#plan\n")
    assert excinfo.value.code == "analyze_sase_block:ModuleNotFoundError"
    assert isinstance(excinfo.value, SaseApiError)


def test_impl_with_a_failing_import_inside_the_call_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.macro.sase_block as module

    def boom(text: str, **kwargs: Any) -> None:
        raise ImportError("sase_core_rs is gone")

    monkeypatch.setattr(module, "analyze_sase_block", boom)
    with pytest.raises(sase_api.SaseBlockAnalyzerUnavailableError):
        sase_api.SaseBlockAnalyzerImpl().analyze("#plan\n")


def test_impl_with_a_stale_core_binding_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.macro.sase_block as module

    def stale(text: str, **kwargs: Any) -> None:
        raise AttributeError("does not expose binding 'analyze_sase_block'")

    monkeypatch.setattr(module, "analyze_sase_block", stale)
    monkeypatch.setattr(sase_api, "_sase_block_binding_present", lambda: False)
    with pytest.raises(sase_api.SaseBlockAnalyzerUnavailableError) as excinfo:
        sase_api.SaseBlockAnalyzerImpl().analyze("#plan\n")
    assert excinfo.value.code == "analyze_sase_block:AttributeError"


def test_impl_wraps_an_unexpected_failure_without_block_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.macro.sase_block as module

    def boom(text: str, **kwargs: Any) -> None:
        raise RuntimeError(f"cannot analyze {text}")

    monkeypatch.setattr(module, "analyze_sase_block", boom)
    with pytest.raises(SaseApiError) as excinfo:
        sase_api.SaseBlockAnalyzerImpl().analyze("PRIVATE-MARKER $(echo hi)\n")
    assert not isinstance(excinfo.value, sase_api.SaseBlockAnalyzerUnavailableError)
    assert excinfo.value.code == "analyze_sase_block:RuntimeError"
    assert "PRIVATE-MARKER" not in str(excinfo.value)


def test_impl_wraps_an_attribute_error_when_the_binding_is_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.macro.sase_block as module

    def bug(text: str, **kwargs: Any) -> None:
        raise AttributeError("a real bug")

    monkeypatch.setattr(module, "analyze_sase_block", bug)
    monkeypatch.setattr(sase_api, "_sase_block_binding_present", lambda: True)
    with pytest.raises(SaseApiError) as excinfo:
        sase_api.SaseBlockAnalyzerImpl().analyze("#plan\n")
    assert not isinstance(excinfo.value, sase_api.SaseBlockAnalyzerUnavailableError)
    assert excinfo.value.code == "analyze_sase_block:AttributeError"


def test_impl_wraps_a_result_it_cannot_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.macro.sase_block as module

    monkeypatch.setattr(
        module, "analyze_sase_block", lambda text, **kwargs: SimpleNamespace()
    )
    with pytest.raises(SaseApiError, match="analyze_sase_block failed"):
        sase_api.SaseBlockAnalyzerImpl().analyze("#plan\n")


def test_fake_analyzer_answers_by_text_and_records_calls() -> None:
    plan = sase_api.SaseBlockAnalysisFacts(plan_requested=True)
    found = sase_api.SaseBlockAnalysisFacts(
        project_refs=(
            sase_api.SaseBlockProjectRefFacts(
                form="plus_tag", name="widget", target="widget"
            ),
        )
    )
    fake = sase_api.FakeSaseBlockAnalyzer(
        results={"#plan\n": plan}, discovery={"+widget\n": found}
    )
    assert fake.analyze("#plan\n", project="p") is plan
    assert (
        fake.analyze("+widget\n", include_macros=False, project_targets=_TARGETS)
        is found
    )
    # A discovery answer is not served to the effective-project pass.
    assert fake.analyze("+widget\n") is fake.default
    assert fake.analyze("other\n", include_macros=False) is fake.default
    assert [(c.project, c.include_macros) for c in fake.calls] == [
        ("p", True),
        (None, False),
        (None, True),
        (None, False),
    ]
    assert fake.calls[1].project_targets == tuple(_TARGETS)
    assert fake.calls[0].project_targets is None
    assert "#plan" not in repr(fake.calls[0])


def test_fake_analyzer_can_be_unavailable_or_failing() -> None:
    down = sase_api.FakeSaseBlockAnalyzer(unavailable=True)
    with pytest.raises(sase_api.SaseBlockAnalyzerUnavailableError):
        down.analyze("#plan\n")
    broken = sase_api.FakeSaseBlockAnalyzer(failure=RuntimeError("x"))
    with pytest.raises(SaseApiError) as excinfo:
        broken.analyze("#plan\n")
    assert not isinstance(excinfo.value, sase_api.SaseBlockAnalyzerUnavailableError)
    assert len(down.calls) == len(broken.calls) == 1


@pytest.fixture
def fresh_section_probe() -> Iterator[None]:
    section_probe.cache_clear()
    yield
    section_probe.cache_clear()


@pytest.mark.parametrize(
    ("adapter", "accepts", "available"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_the_section_probe_needs_the_adapter_and_the_validator(
    monkeypatch: pytest.MonkeyPatch,
    fresh_section_probe: None,
    adapter: bool,
    accepts: bool,
    available: bool,
) -> None:
    import sase.task_types as task_types

    seen: list[Any] = []

    def validate(spec: Any) -> str:
        seen.append(spec)
        if not accepts:
            raise ValueError("unknown role 'section'")
        return "0" * 64

    monkeypatch.setattr(task_types, "validate_task_type_spec", validate)
    if adapter:
        monkeypatch.setattr(
            task_types, "render_task_type_sections", lambda issue: [], raising=False
        )
    else:
        monkeypatch.delattr(task_types, "render_task_type_sections", raising=False)

    assert section_probe() is available
    # One answer per process: the spec and the draft can never disagree.
    monkeypatch.setattr(task_types, "validate_task_type_spec", lambda spec: 1 / 0)
    assert section_probe() is available
    if adapter:
        (spec,) = seen
        (field,) = spec["fields"]
        assert "section" in field["role"] and field["quoted_data"] is True


def test_the_section_probe_says_no_without_sase(
    monkeypatch: pytest.MonkeyPatch, fresh_section_probe: None
) -> None:
    monkeypatch.setitem(sys.modules, "sase.task_types", None)
    assert section_probe() is False


def test_detect_sase_block_support_uses_the_injected_probe() -> None:
    assert sase_api.detect_sase_block_support(has_analyzer=lambda: True).ready
    support = sase_api.detect_sase_block_support(has_analyzer=lambda: False)
    assert support == sase_api.SaseBlockSupport(available=False)
    assert not support.ready


def test_detect_sase_block_support_without_the_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "sase.macro.sase_block", None)
    assert not sase_api.detect_sase_block_support().ready


@pytest.mark.contract
def test_installed_sase_exposes_the_sase_block_analyzer() -> None:
    assert sase_api.detect_sase_block_support().ready
    import sase.macro.sase_block as module

    params = inspect.signature(module.analyze_sase_block).parameters
    for name in ("text", "project", "include_macros", "project_targets", "macros"):
        assert name in params, name


@pytest.mark.contract
def test_installed_sase_discovery_pass_resolves_a_project_override() -> None:
    facts = sase_api.SaseBlockAnalyzerImpl().analyze(
        "+widget %m:@xlarge\n#plan\n",
        include_macros=False,
        project_targets=_TARGETS,
    )
    assert not facts.has_errors
    (ref,) = facts.top_level_project_refs
    assert (ref.target, ref.leading, ref.resolved) == ("widget", True, True)
    assert facts.explicit_project_identity == "gh_acme__widget"
    # The discovery pass loads no macro catalog, so nothing resolves.
    assert [m.resolved_name for m in facts.macros] == [None]
    assert [d.canonical_name for d in facts.directives] == ["model"]
    assert facts.sets_model is True


@pytest.mark.contract
def test_installed_sase_refuses_an_unknown_project_override() -> None:
    facts = sase_api.SaseBlockAnalyzerImpl().analyze(
        "+nope\n", include_macros=False, project_targets=_TARGETS
    )
    assert [d.code for d in facts.errors] == ["unresolved_project_override"]
    assert facts.explicit_project_identity is None
    (ref,) = facts.project_refs
    assert not ref.resolved


@pytest.mark.contract
def test_installed_sase_plan_and_command_substitution_flags() -> None:
    facts = sase_api.SaseBlockAnalyzerImpl().analyze(
        "#plan\n$(echo hi)\n", include_macros=True, project_targets=_TARGETS, macros=[]
    )
    assert facts.has_command_substitution is True
    plain = sase_api.SaseBlockAnalyzerImpl().analyze(
        "%m:@xlarge\n", include_macros=True, project_targets=_TARGETS, macros=[]
    )
    assert plain.has_command_substitution is False
    assert plain.output_stores == ("beads", "agents", "primary")
    assert plain.plan_requested is False and plain.linker_requested is False


def test_analyzer_impl_handles_allow_swarms_on_new_and_old_sase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.macro.sase_block as module

    seen_new: dict[str, Any] = {}

    def new_analyze(
        text: str,
        *,
        project: str | None = None,
        include_macros: bool = True,
        project_targets: Any = None,
        macros: Any = None,
        allow_swarms: bool = False,
    ) -> SimpleNamespace:
        seen_new.update(allow_swarms=allow_swarms, text=text)
        base = _fake_sase_analysis()
        base.step_count = 2
        base.fork_count = 1
        return base

    monkeypatch.setattr(module, "analyze_sase_block", new_analyze)
    facts = sase_api.SaseBlockAnalyzerImpl().analyze("A\n---\nB\n", allow_swarms=True)
    assert seen_new == {"text": "A\n---\nB\n", "allow_swarms": True}
    assert (facts.step_count, facts.fork_count, facts.is_multi_agent) == (2, 1, True)

    seen_old: dict[str, Any] = {}

    def old_analyze(
        text: str,
        *,
        project: str | None = None,
        include_macros: bool = True,
        project_targets: Any = None,
        macros: Any = None,
    ) -> SimpleNamespace:
        seen_old.update(text=text)
        return _fake_sase_analysis()

    monkeypatch.setattr(module, "analyze_sase_block", old_analyze)
    old_facts = sase_api.SaseBlockAnalyzerImpl().analyze("Fix it.\n", allow_swarms=True)
    assert seen_old == {"text": "Fix it.\n"}
    assert (old_facts.step_count, old_facts.fork_count, old_facts.is_multi_agent) == (
        0,
        0,
        False,
    )


def test_task_swarm_planner_impl_copies_facts_without_prompt_or_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    seen: dict[str, Any] = {}
    fake_module = types.ModuleType("sase.bead.task_swarm_plan")

    def fake_plan(
        block: str, *, bead_id: str, project: str, size: str | None = None
    ) -> Any:
        seen.update(block=block, bead_id=bead_id, project=project, size=size)
        if block == "none":
            return None
        if block == "refused":
            return SimpleNamespace(
                bead_id=bead_id,
                agents=(),
                owner=None,
                owner_added=False,
                output_stores=(),
                fingerprint="",
                plans=False,
                refusal=SimpleNamespace(
                    code="repeat",
                    message="Use ---.",
                    detail="SECRET prompt text",
                ),
            )
        return SimpleNamespace(
            bead_id=bead_id,
            agents=(
                SimpleNamespace(
                    name="opus",
                    full_name=f"{bead_id}.opus",
                    step=1,
                    model="opus",
                    waits_for=(),
                    external_waits=("sase-3",),
                    saves_diff=True,
                    drafts_plan=False,
                    prompt="SECRET prompt text",
                ),
                SimpleNamespace(
                    name="land",
                    full_name=f"{bead_id}.land",
                    step=2,
                    model=None,
                    waits_for=(f"{bead_id}.opus",),
                    external_waits=(),
                    saves_diff=False,
                    drafts_plan=False,
                    prompt="",
                ),
            ),
            owner=f"{bead_id}.land",
            owner_added=True,
            output_stores=("beads", "agents", "primary"),
            fingerprint="f" * 64,
            plans=True,
            refusal=None,
        )

    fake_module.plan_task_swarm = fake_plan  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sase.bead.task_swarm_plan", fake_module)

    planner = sase_api.TaskSwarmPlannerImpl()
    assert planner.plan("none", bead_id="b-1", project="gh_a__b") is None
    planned = planner.plan("fork", bead_id="b-1", project="gh_a__b")
    assert seen == {
        "block": "fork",
        "bead_id": "b-1",
        "project": "gh_a__b",
        "size": None,
    }
    planner.plan("fork", bead_id="b-1", project="gh_a__b", size="large")
    assert seen["size"] == "large"
    assert planned is not None
    assert planned.owner == "b-1.land"
    assert planned.owner_name == "land"
    assert planned.owner_added is True
    assert planned.plans is True
    assert planned.agents[0].external_waits == ("sase-3",)
    assert "SECRET" not in repr(planned)

    refused = planner.plan("refused", bead_id="b-1", project="gh_a__b")
    assert refused is not None and refused.refusal is not None
    assert refused.refusal.code == "repeat"
    assert refused.owner_name is None
    assert "SECRET" not in repr(refused)

    # Fallback owner_name when owner isn't listed in agents.
    fallback = sase_api.TaskSwarmPlanFacts(bead_id="b-1", owner="b-1.custom")
    assert fallback.owner_name == "custom"


def test_task_swarm_planner_impl_unavailable_and_error_wrapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    monkeypatch.setitem(sys.modules, "sase.bead.task_swarm_plan", None)
    with pytest.raises(sase_api.TaskSwarmPlannerUnavailableError):
        sase_api.TaskSwarmPlannerImpl().plan("A\n---\nB", bead_id="b-1", project="p")

    fake_module = types.ModuleType("sase.bead.task_swarm_plan")

    def boom_import(*_a: Any, **_kw: Any) -> Any:
        raise ImportError("missing sase_core_rs")

    fake_module.plan_task_swarm = boom_import  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sase.bead.task_swarm_plan", fake_module)
    with pytest.raises(sase_api.TaskSwarmPlannerUnavailableError):
        sase_api.TaskSwarmPlannerImpl().plan("A\n---\nB", bead_id="b-1", project="p")

    def stale_binding(*_a: Any, **_kw: Any) -> Any:
        raise AttributeError("analyze_swarm_shape missing")

    fake_module.plan_task_swarm = stale_binding  # type: ignore[attr-defined]
    monkeypatch.setattr(sase_api, "_task_swarm_planner_present", lambda: False)
    with pytest.raises(sase_api.TaskSwarmPlannerUnavailableError):
        sase_api.TaskSwarmPlannerImpl().plan("A\n---\nB", bead_id="b-1", project="p")

    monkeypatch.setattr(sase_api, "_task_swarm_planner_present", lambda: True)
    with pytest.raises(SaseApiError) as excinfo:
        sase_api.TaskSwarmPlannerImpl().plan("A\n---\nB", bead_id="b-1", project="p")
    assert not isinstance(excinfo.value, sase_api.TaskSwarmPlannerUnavailableError)

    def runtime_boom(block: str, **_kw: Any) -> Any:
        raise RuntimeError(f"cannot plan {block}")

    fake_module.plan_task_swarm = runtime_boom  # type: ignore[attr-defined]
    with pytest.raises(SaseApiError) as excinfo:
        sase_api.TaskSwarmPlannerImpl().plan(
            "PRIVATE-MARKER\n---\nB", bead_id="b-1", project="p"
        )
    assert "PRIVATE-MARKER" not in str(excinfo.value)

    fake_module.plan_task_swarm = lambda *_a, **_kw: SimpleNamespace()  # type: ignore[attr-defined]
    with pytest.raises(SaseApiError, match="plan_task_swarm failed"):
        sase_api.TaskSwarmPlannerImpl().plan("A\n---\nB", bead_id="b-1", project="p")


def test_fake_task_swarm_planner_and_support_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = sase_api.TaskSwarmPlanFacts(bead_id="b-1", owner="b-1.s2")
    fake = sase_api.FakeTaskSwarmPlanner(results={"A\n---\nB": plan})
    assert fake.plan("A\n---\nB", bead_id="b-1", project="p") is plan
    assert fake.plan("other", bead_id="b-1", project="p") is None
    assert "A\n---\nB" not in repr(fake.calls[0])

    down = sase_api.FakeTaskSwarmPlanner(unavailable=True)
    with pytest.raises(sase_api.TaskSwarmPlannerUnavailableError):
        down.plan("A\n---\nB", bead_id="b-1", project="p")

    broken = sase_api.FakeTaskSwarmPlanner(failure=RuntimeError("boom"))
    with pytest.raises(SaseApiError) as excinfo:
        broken.plan("A\n---\nB", bead_id="b-1", project="p")
    assert not isinstance(excinfo.value, sase_api.TaskSwarmPlannerUnavailableError)

    assert sase_api.detect_task_swarm_support(has_planner=lambda: True).ready
    assert not sase_api.detect_task_swarm_support(has_planner=lambda: False).ready
    monkeypatch.setitem(sys.modules, "sase.bead.task_swarm_plan", None)
    assert not sase_api.detect_task_swarm_support().ready


@pytest.mark.contract
@pytest.mark.skipif(
    not sase_api.detect_task_swarm_support().ready,
    reason="installed sase lacks plan_task_swarm",
)
def test_installed_sase_exposes_plan_task_swarm() -> None:
    assert sase_api.detect_task_swarm_support().ready
    import sase.bead.task_swarm_plan as module

    params = inspect.signature(module.plan_task_swarm).parameters
    for name in ("block", "bead_id", "project"):
        assert name in params, name
    planned = sase_api.TaskSwarmPlannerImpl().plan(
        "%{%m:opus | %m:sonnet} Fix it.",
        bead_id="bob-preview",
        project="sase",
    )
    assert planned is not None and planned.refusal is None
    assert [agent.name for agent in planned.agents] == ["opus", "sonnet", "land"]
    assert planned.owner_name == "land" and planned.owner_added is True


# --------------------------------------------------------------------------- #
# Copies of linked tasks
# --------------------------------------------------------------------------- #


def _file(name: str, kind: str) -> dict[str, Any]:
    import hashlib

    data = name.encode()
    return {
        "name": name,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
        "mime_type": kind,
        "visibility": "private",
    }


PICTURE = {**_file("image-1.png", "image/png"), "image": {"width": 8, "height": 6}}
COPY = _file("linked-beds.md", "text/markdown")
COPIED = "this task — links to → “Plan the beds”\n  ready · snapshot: linked-beds.md"


def _copying(*, picture: bool) -> BeadDraft:
    """A draft whose linked task was just uploaded, with or without its own file."""
    fields = bob_task_fields(
        request_digest=DIGEST, generation=1, bob_task="Ship", linked_tasks=COPIED
    )
    own: dict[str, Any] = {}
    if picture:
        note = "Attachments mirrored from the Bob task.\n\n@attachment:image-1.png"
        own = {"initial_note": note, "attachments": (PICTURE,)}
    return _draft(fields=fields, copies=(COPY,), **own)


def _stored(store: Path, bead_id: str) -> Any:
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(cwd=store, no_push=True) as mutation:
        return mutation.project.show(bead_id)


@pytest.mark.contract
@pytest.mark.parametrize("picture", [False, True])
def test_copies_go_on_a_note_of_their_own_in_the_same_mutation(
    store: Path, monkeypatch: pytest.MonkeyPatch, picture: bool
) -> None:
    from sase.bead import cli_common

    opened: list[Any] = []
    real = cli_common.bead_store_mutation

    @contextmanager
    def spy(*args: Any, **kwargs: Any) -> Iterator[Any]:
        with real(*args, **kwargs) as mutation:
            opened.append(mutation)
            yield mutation

    draft = _copying(picture=picture)
    with monkeypatch.context() as patch:
        patch.setattr(cli_common, "bead_store_mutation", spy)
        created = draft_in_store(store, REF, draft).created
    # sase commits a mutation once, when it ends.
    (mutation,) = opened
    assert created is not None
    assert mutation.commit_message == f"chore(beads): draft bob bead {created.id}"
    issue = _stored(store, created.id)
    assert issue.task_type_fields == draft.fields
    files = [[item.name for item in note.attachments] for note in issue.notes]
    assert files == [["image-1.png"]] * picture + [["linked-beds.md"]]
    assert issue.notes[-1].text == (
        "Linked tasks copied from Bob, for context.\n\n@attachment:linked-beds.md"
    )


@pytest.mark.contract
@pytest.mark.parametrize("picture", [False, True])
@pytest.mark.parametrize("retry", ["same copy", "other copy", "no copy"])
def test_recovery_compares_only_the_tasks_own_files(
    store: Path, picture: bool, retry: str
) -> None:
    from bob_sase.store import MemoryUploader, recovered_draft_matches, verify_recovered

    first = _copying(picture=picture)
    created = draft_in_store(store, REF, first).created
    assert created is not None
    other = (_file("linked-other.md", "text/markdown"),)
    copies = {"same copy": first.copies, "other copy": other, "no copy": ()}[retry]
    draft = replace(first, copies=copies)
    (found,) = draft_in_store(store, REF, draft).matches
    own = [PICTURE] if picture else []
    assert [item.name for item in found.attachments] == [item["name"] for item in own]
    assert found.initial_note == (first.initial_note or "")
    # Only the task's own bytes are looked for in the destination.
    uploader = MemoryUploader(stored={item["sha256"]: b"" for item in own})
    assert recovered_draft_matches(draft, found)
    assert verify_recovered(found, uploader=uploader)
    # Its own files still count: a draft without them, or with others, is not this bead.
    plain = _copying(picture=not picture)
    assert not recovered_draft_matches(plain, found)


@pytest.mark.contract
@pytest.mark.parametrize("picture", [False, True])
def test_a_refused_file_is_reported_on_the_bead_and_never_fails_it(
    store: Path, picture: bool
) -> None:
    draft = _copying(picture=picture)
    broken = replace(draft, copies=({**COPY, "sha256": "not a digest"},))
    created = draft_in_store(store, REF, broken).created
    assert created is not None
    issue = _stored(store, created.id)
    assert len(issue.notes) == 1 + picture and not issue.notes[-1].attachments
    assert issue.notes[-1].text == (
        "Linked tasks copied from Bob, for context.\n\n"
        "The copies could not be attached. Ignore the snapshot names in Linked Tasks."
    )
    (found,) = draft_in_store(store, REF, draft).matches
    assert sase_api.draft_manifest_matches(draft, found)


# --------------------------------------------------------------------------- #
# Canceling a bead along with its agents
# --------------------------------------------------------------------------- #

PROJECT = "gh_o__p"


@pytest.fixture
def cancels(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[sase_api.SaseBeadCancels]:
    """The real adapter on a throwaway store, in the environment of a sase job."""
    from sase.bead import store_locator
    from sase.bead.changes.origin import bead_event_origin_env

    for name, value in bead_event_origin_env("host").items():
        monkeypatch.setenv(name, value)
    for name in [name for name in os.environ if name.startswith("SASE_AGENT")]:
        monkeypatch.delenv(name)
    monkeypatch.setattr(sase_api, "_schedule_convergence", lambda _project: None)
    monkeypatch.setattr("sase.agent.bead_cancel.cancel_stops_agents", lambda: True)
    monkeypatch.setattr(
        store_locator, "canonical_beads_dir_for_project", lambda _name: None
    )
    with _opener_for(store) as (opener, _calls):
        yield sase_api.SaseBeadCancels(open_store=opener)


def _agent_at_work(bead_id: str) -> tuple[Path, subprocess.Popen[bytes]]:
    """A running turn of ``bead_id``, as ``sase bob claim`` leaves its metadata."""
    from sase.core.paths import sase_projects_dir
    from sase.core.process_identity import process_identity_token

    child = subprocess.Popen(["sleep", "300"])
    turn = sase_projects_dir() / PROJECT / "artifacts/ace-run/202612/24/20261224120000"
    turn.mkdir(parents=True)
    meta = {
        "name": bead_id,
        "pid": child.pid,
        "process_identity": process_identity_token(child.pid),
        "run_started_at": "2026-12-24T12:00:00Z",
        "lifecycle_phase": "provider_running",
    }
    (turn / "agent_meta.json").write_text(json.dumps(meta), encoding="utf-8")
    assert sase_api.bind_turn_bead(turn, bead_id, env={})
    return turn, child


@pytest.mark.contract
def test_canceling_a_bead_stops_the_agent_that_claimed_it(
    store: Path, cancels: sase_api.SaseBeadCancels
) -> None:
    bead = _drafted(store, 2)
    assert cancels.ready()
    assert cancels.inspect(PROJECT, bead) is None  # Open: nobody canceled it.
    _turn, child = _agent_at_work(bead)
    try:
        work = cancels.cancel(
            PROJECT, bead, reason="task canceled in Bob", seconds=60.0
        )
        assert work == sase_api.CanceledWork(remaining=False, commits=0)
        assert child.wait(timeout=10) != 0
    finally:
        child.kill()
        child.wait()
    found = bead_in_store(store, bead)
    assert found is not None and found.is_closed and found.resolution == "canceled"
    assert cancels.inspect(PROJECT, bead) == work


@pytest.mark.contract
def test_a_repeated_cancel_adds_nothing_to_the_bead(
    store: Path, cancels: sase_api.SaseBeadCancels
) -> None:
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    bead = _drafted(store, 2)

    def close_event() -> str:
        with open_bead_project_for_beads_dir(_beads_dir(store)) as project:
            issue = project.show(bead)
        assert issue.close_reason == "task canceled in Bob"
        return str(issue.close_event_id)

    events = []
    for _ in range(2):
        work = cancels.cancel(
            PROJECT, bead, reason="task canceled in Bob", seconds=30.0
        )
        assert work == sase_api.CanceledWork(remaining=False)
        events.append(close_event())
    assert events[0] == events[1]


@pytest.mark.contract
def test_a_cancel_closes_everything_open_below_the_bead(
    store: Path, cancels: sase_api.SaseBeadCancels
) -> None:
    bead = _drafted(store, 2)
    epic = _child_epic(store, bead)
    assert cancels.cancel(PROJECT, bead, reason="x", seconds=30.0) is not None
    below = {row["id"]: row for row in issue_tree_in_store(store)}[epic]
    assert (below["status"], below["resolution"]) == ("closed", "canceled")


@pytest.mark.contract
@pytest.mark.parametrize("resolution", ["done", "canceled"])
def test_a_bead_its_agent_closed_was_not_canceled_by_a_person(
    store: Path, cancels: sase_api.SaseBeadCancels, resolution: str
) -> None:
    from sase.bead.changes.origin import bead_event_origin
    from sase.bead.cli_common import bead_store_mutation

    bead = _drafted(store, 2)
    with (
        bead_event_origin("agent"),
        bead_store_mutation(cwd=store, no_push=True) as mutation,
    ):
        if resolution == "done":
            mutation.project.record_return(
                bead, outcome="done", summary="x", verify="x", no_evidence="x"
            )
        mutation.project.close(
            [bead],
            reason="mine",
            resolution=resolution,
            force=resolution == "canceled",
        )
        mutation.commit("chore(beads): close")
    before = bead_in_store(store, bead)
    assert cancels.cancel(PROJECT, bead, reason="x", seconds=30.0) is None
    assert cancels.inspect(PROJECT, bead) is None
    assert bead_in_store(store, bead) == before


@pytest.mark.contract
@pytest.mark.parametrize(
    ("origin", "keep", "stops"),
    [
        ("agent", False, False),
        ("human", True, False),
        ("human", False, True),
        ("bridge", False, True),
    ],
)
def test_target_cancels_use_core_and_the_same_store_read(
    store: Path, origin: str, keep: bool, stops: bool
) -> None:
    from sase.bead.changes.origin import bead_event_origin
    from sase.bead.cli_common import bead_store_mutation

    target = _sase_task(store, "Replace the timer")
    named = WorksOn(target, "never")
    run = draft_in_store(store, REF, _draft(works_on=named)).created
    assert run is not None
    with (
        bead_event_origin(origin),
        bead_store_mutation(cwd=store, no_push=True) as mutation,
    ):
        mutation.project.add_dependency(target, run.id)
        mutation.project.close([target], resolution="canceled", keep_agents=keep)
        mutation.commit("cancel target")
    with _opener_for(store) as (opener, calls):
        reads = sase_api.RunReads()
        beads = SaseBeads(open_store=opener).for_run(reads)
        cancels = sase_api.SaseBeadCancels(open_store=opener).for_run(reads)
        assert beads.bead(PROJECT, run.id) == run
        assert cancels.target_canceled(PROJECT, target) is stops
        assert beads.bead(PROJECT, target).is_closed
        assert calls == [PROJECT]


@pytest.mark.contract
def test_a_cancel_that_did_not_reach_the_remote_is_not_over(
    store: Path, cancels: sase_api.SaseBeadCancels, monkeypatch: pytest.MonkeyPatch
) -> None:
    bead = _drafted(store, 2)
    with monkeypatch.context() as offline:
        offline.setattr(sase_api, "_publish", lambda _dir, bead_id: (False, bead_id))
        work = cancels.cancel(PROJECT, bead, reason="x", seconds=30.0)
        assert work == sase_api.CanceledWork(remaining=True)
    work = cancels.cancel(PROJECT, bead, reason="x", seconds=30.0)
    assert work == sase_api.CanceledWork(remaining=False)


@pytest.mark.contract
def test_a_look_prefers_the_store_that_people_write_to(
    store: Path, cancels: sase_api.SaseBeadCancels, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead import store_locator

    bead = _drafted(store, 2)
    assert cancels.cancel(PROJECT, bead, reason="x", seconds=30.0) is not None

    def closed(_project: str) -> Any:
        raise AssertionError("no lease is needed")

    monkeypatch.setattr(
        store_locator,
        "canonical_beads_dir_for_project",
        lambda _name: _beads_dir(store),
    )
    cancels._open_store = closed
    assert cancels.inspect(PROJECT, bead) == sase_api.CanceledWork(remaining=False)


def test_a_store_that_cannot_be_opened_is_a_sase_error() -> None:
    def closed(_project: str) -> Any:
        raise RuntimeError("busy")

    broken = sase_api.SaseBeadCancels(open_store=closed)
    with pytest.raises(SaseApiError, match="bead_cancel"):
        broken.cancel("p", "p-1", reason="x", seconds=1.0)
    with pytest.raises(SaseApiError, match="bead_inspect_agents"):
        broken.inspect("p", "p-1")


@pytest.mark.contract
@pytest.mark.parametrize("missing", ["module", "function", "core rule", "setting"])
def test_an_older_sase_cannot_stop_anyone(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    from sase.agent import bead_cancel, bead_stop

    monkeypatch.setattr(bead_cancel, "cancel_stops_agents", lambda: True)
    assert sase_api.bead_cancel_available()
    if missing == "module":
        monkeypatch.setitem(sys.modules, "sase.agent.bead_stop", None)
    elif missing == "function":
        monkeypatch.setattr(bead_stop, "stop_bead_agents", None)
    elif missing == "core rule":

        def refuse(*_args: Any) -> Any:
            raise AttributeError("sase_core_rs has no bead_cancel_verdicts")

        monkeypatch.setattr(bead_cancel, "bead_cancel_verdicts", refuse)
    else:
        monkeypatch.setattr(bead_cancel, "cancel_stops_agents", lambda: False)
    assert not sase_api.bead_cancel_available()
    cancels = sase_api.SaseBeadCancels()
    assert not cancels.ready()
    monkeypatch.undo()
    assert not cancels.ready()  # One tick asks once.


# --------------------------------------------------------------------------- #
# Running-agent bead takeover & plan-target contracts
# --------------------------------------------------------------------------- #


@pytest.mark.contract
def test_assign_in_progress_still_refuses_a_held_bead(store: Path) -> None:
    bead = _drafted(store, 1)
    assigned = sase_api.assign_in_progress_in_store(store, bead, assignee="worker-1")
    assert assigned.status == "in_progress" and assigned.assignee == "worker-1"
    with pytest.raises(SaseApiError, match="bead_assign"):
        sase_api.assign_in_progress_in_store(store, bead, assignee="worker-2")


@pytest.mark.contract
def test_sase_plan_resolver_reads_real_plan_target(
    store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead import store_locator
    from sase.bead.cross_project import BeadStoreOrigin

    bead_id = _drafted(store, 1)
    beads_dir = _beads_dir(store)
    plan_file = tmp_path / "202612" / "rescue_plan.md"
    plan_file.parent.mkdir(parents=True)
    plan_file.write_text(
        f"---\ntier: tale\nproject: bob-cli\nbead: {bead_id}\n---\n\n# Plan\n",
        encoding="utf-8",
    )

    origin = BeadStoreOrigin(
        project_key=PROJECT,
        project_label="bob-cli",
        primary_workspace=store,
        beads_dir=beads_dir,
    )
    monkeypatch.setattr(
        "sase.bead.cross_project.origin_for_project_ref",
        lambda ref: origin if ref in (PROJECT, "bob-cli") else None,
    )
    monkeypatch.setattr(
        store_locator,
        "canonical_beads_dir_for_project",
        lambda project: beads_dir if project == PROJECT else None,
    )

    resolver = sase_api.SasePlanResolver()
    assert resolver.locate(str(plan_file)) == (plan_file,)
    resolved = resolver.resolve(plan_file)
    assert resolved.tier == "tale"
    assert resolved.project == PROJECT
    assert resolved.awaiting_approval is None
    assert resolved.bead is not None
    assert resolved.bead.id == bead_id
    assert resolved.bead.state == "open"
    assert resolved.bead.bead is not None
    assert resolved.bead.bead.task_type == "bob"


@pytest.mark.contract
def test_sase_running_bead_claimer_enforces_real_takeover_rule(
    store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sase.bead import store_locator
    from sase.bead.cli_common import bead_store_mutation
    from sase.core.bead_mutation_facade import recover_failed_closes
    from sase.core.stranded_work_facade import (
        StrandedWorkReport,
        StrandedWorkVerdict,
    )

    beads_dir = _beads_dir(store)

    @contextmanager
    def writable(project: str, **_kwargs: Any) -> Iterator[Any]:
        assert project == PROJECT
        yield SimpleNamespace(
            context=SimpleNamespace(checkout_dir=store, workspace_num=0)
        )

    monkeypatch.setattr(
        "sase.bead.background_store.writable_bead_store_for_machine", writable
    )
    monkeypatch.setattr(
        "sase.sdd.store.resolve_sdd_store",
        lambda *_a, **_kw: SimpleNamespace(
            is_in_tree=False, kind_root=lambda _k: beads_dir
        ),
    )
    monkeypatch.setattr("sase.sdd.store.ensure_sdd_kind_clone", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "sase.sdd.files.commit_sdd_store_files", lambda *_a, **_kw: True
    )
    monkeypatch.setattr(
        "sase.bead.sync.publish_bead_claim",
        lambda *_a, **_kw: SimpleNamespace(pushed=True),
    )
    monkeypatch.setattr(
        store_locator,
        "canonical_beads_dir_for_project",
        lambda project: beads_dir if project == PROJECT else None,
    )

    claimer = sase_api.SaseRunningBeadClaimer()

    # 1. Ordinary claim on an open Bob bead.
    open_bead = _drafted(store, 1)
    art = tmp_path / "run-1"
    art.mkdir()
    first = claimer.claim(PROJECT, open_bead, agent_name="worker-1", artifacts_dir=art)
    assert first.bead.status == "in_progress"
    assert first.bead.assignee == "worker-1"
    assert first.taken_over_from is None
    assert first.notice is None

    # 2. Refusals driven by real sase-core takeover rule verdicts.
    def set_verdict(verdict: StrandedWorkVerdict | None) -> None:
        verdicts = () if verdict is None else (verdict,)
        monkeypatch.setattr(
            "sase.bead.takeover.reduce_stranded_work",
            lambda _facts: StrandedWorkReport(verdicts=verdicts),
        )

    # Live owner (running) -> refused both in dry-run check and in claim.
    set_verdict(
        StrandedWorkVerdict(
            bead_id=open_bead,
            kind="task",
            state="owned",
            reason="running",
            owner="worker-1",
        )
    )
    with pytest.raises(sase_api.BeadTakeoverRefused, match="worker-1 is working"):
        claimer.check_takeover(PROJECT, open_bead, agent_name="worker-2")
    with pytest.raises(sase_api.BeadTakeoverRefused, match="sase agent kill"):
        claimer.claim(PROJECT, open_bead, agent_name="worker-2", artifacts_dir=art)

    # Delegated to open child epic -> refused.
    set_verdict(
        StrandedWorkVerdict(
            bead_id=open_bead,
            kind="task",
            state="delegated",
            delegates=("bob-cli-99",),
        )
    )
    with pytest.raises(sase_api.BeadTakeoverRefused, match="bob-cli-99"):
        claimer.claim(PROJECT, open_bead, agent_name="worker-2", artifacts_dir=art)

    # Blocked by unresumed descendant -> refused.
    set_verdict(
        StrandedWorkVerdict(
            bead_id=open_bead,
            kind="task",
            state="blocked",
            blocked_by=("bob-cli-88",),
        )
    )
    with pytest.raises(sase_api.BeadTakeoverRefused, match="bob-cli-88"):
        claimer.claim(PROJECT, open_bead, agent_name="worker-2", artifacts_dir=art)

    # Settling within the two-minute grace window -> refused with seconds left.
    set_verdict(
        StrandedWorkVerdict(
            bead_id=open_bead,
            kind="task",
            state="settling",
            owner="worker-1",
            since=time.time() - 30.0,
        )
    )
    with pytest.raises(sase_api.BeadTakeoverRefused, match="less than two minutes"):
        claimer.claim(PROJECT, open_bead, agent_name="worker-2", artifacts_dir=art)

    # Unknown / unproven end -> refused.
    set_verdict(None)
    with pytest.raises(sase_api.BeadTakeoverRefused, match="nothing here proves"):
        claimer.claim(PROJECT, open_bead, agent_name="worker-2", artifacts_dir=art)

    # 3. Proven stranded (dead) -> takeover succeeds with notice.
    set_verdict(
        StrandedWorkVerdict(
            bead_id=open_bead,
            kind="task",
            state="stranded",
            reason="failed",
            last_turn="worker-1",
            since=time.time() - 600.0,
        )
    )
    claimer.check_takeover(PROJECT, open_bead, agent_name="worker-2")
    taken = claimer.claim(PROJECT, open_bead, agent_name="worker-2", artifacts_dir=art)
    assert taken.bead.assignee == "worker-2"
    assert taken.taken_over_from == "worker-1"
    assert taken.notice is not None and "`worker-1`" in taken.notice

    # 4. Unfinished close (completion_failure on an open bead) -> refused.
    failed_close = _drafted(store, 2)
    sase_api.assign_in_progress_in_store(store, failed_close, assignee="worker-1")
    with monkeypatch.context() as patch:
        patch.setenv("SASE_AGENT", "1")
        patch.setenv("SASE_AGENT_NAME", "worker-1")
        patch.setenv("SASE_ARTIFACTS_DIR", str(art))
        patch.setenv("SASE_AGENT_TIMESTAMP", "run-1")
        with bead_store_mutation(cwd=store, no_push=True) as mutation:
            mutation.project.record_return(
                failed_close,
                outcome="done",
                summary="Done",
                verify="Checked",
                no_evidence="local contract test",
            )
            mutation.project.close([failed_close], reason="done")
            mutation.commit("close before stitch failure")
    report = recover_failed_closes(
        beads_dir,
        {
            "run_id": "run-1",
            "failed_at": "2026-12-29T10:00:00Z",
            "failure_code": "finalizer_failed",
            "evidence_locations": [str(art / "work.patch")],
            "note": "STITCH FAILED: hook failed",
            "actor": "worker-1",
        },
    )
    assert report["changed"], report
    with pytest.raises(sase_api.BeadTakeoverRefused, match="could not be"):
        claimer.claim(PROJECT, failed_close, agent_name="worker-2", artifacts_dir=art)

    # 5. Remote owner on another machine -> refused.
    from sase.core.agent_identity_facade import (
        AgentIdentitySnapshot,
        AgentOwnerIdentity,
    )

    monkeypatch.setattr(
        "sase.bead.changes.session.local_identity",
        lambda: AgentIdentitySnapshot(
            owner=AgentOwnerIdentity(username="tester", machine_name="athena"),
            sibling_machines=("remotehost",),
            known_owner_roots=(),
        ),
    )
    remote_bead = _drafted(store, 3)
    sase_api.assign_in_progress_in_store(
        store, remote_bead, assignee="remotehost.worker-9"
    )
    set_verdict(
        StrandedWorkVerdict(
            bead_id=remote_bead,
            kind="task",
            state="stranded",
            reason="failed",
            last_turn="remotehost.worker-9",
            since=time.time() - 600.0,
        )
    )
    with pytest.raises(sase_api.BeadTakeoverRefused, match="remotehost"):
        claimer.claim(PROJECT, remote_bead, agent_name="worker-2", artifacts_dir=art)
