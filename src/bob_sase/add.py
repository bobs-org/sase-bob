"""Find or capture the open Bob task for an existing task bead."""

from __future__ import annotations

import fcntl
import secrets
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from bob_sase import sase_api
from bob_sase.bead_task import BeadTaskRefused, task_of_bead
from bob_sase.bob_client import BobClient
from bob_sase.capture import capture_task, check_title, choose_note
from bob_sase.config import BobSaseConfig
from bob_sase.errors import BobCommandError, BobContractError, BobSaseError
from bob_sase.for_bead import ForBead, check_bead, is_bead_id, read_for, route_for
from bob_sase.journal import state_dir
from bob_sase.launch import resolve_launch
from bob_sase.models import AgentRequest, RequestFlags, SaseBlock, TaskSnapshot
from bob_sase.sase_block import project_target_wires
from bob_sase.sase_client import SaseClient, SaseProject
from bob_sase.scan import Refusal, classify
from bob_sase.visibility import VisibilityResolver


@dataclass(frozen=True)
class AddResult:
    action: str
    locator: str
    preview: str | None = None


def _existing(
    bob: BobClient, projects: Sequence[SaseProject], bead: str, run: str | None
) -> str | None:
    if run is not None:
        try:
            return task_of_bead(run, bob)
        except BobCommandError as exc:
            # Attachment precedes binding. The task can still be tagged.
            if exc.error_code != "agent_note_missing":
                raise
        except BeadTaskRefused:
            pass

    report = bob.requests_with_blocks()
    analyzer = sase_api.SaseBlockAnalyzerImpl()
    wires = project_target_wires(projects)
    for request in report.requests:
        text = request.sase_block.text
        if not text or bead not in text:
            continue
        facts = analyzer.analyze(text, include_macros=False, project_targets=wires)
        named = read_for(facts, text)
        if isinstance(named, ForBead) and named.bead_id == bead:
            return request.locator
    if report.warnings:
        raise BobContractError(
            "Bob could not check every open task",
            hint="check the warnings from `bob agents requests --sase-blocks`",
        )
    return None


@contextmanager
def _add_lock(dry_run: bool) -> Iterator[None]:
    """Serialize lookup through capture for overlapping jobs on this host."""
    if dry_run:
        yield
        return
    directory = state_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        lock = (directory / "add.lock").open("a")
    except OSError as exc:
        raise BobSaseError("could not open the sase bob add lock") from exc
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError as exc:
            raise BobSaseError("could not lock sase bob add") from exc
        yield


def add_task(
    bead: str,
    title: str | None,
    *,
    agent: bool,
    dry_run: bool,
    keep: bool,
    note: str | None,
    recipe: str | None,
    config: BobSaseConfig,
) -> AddResult:
    if resolve_launch().agent:
        raise BeadTaskRefused(
            "agent_forbidden",
            "Agents cannot create Bob tasks with a sase block, even without #agent.",
        )
    if not is_bead_id(bead):
        raise BeadTaskRefused("invalid_bead", "pass a full task bead ID")
    bob = BobClient(config.bob_bin)
    sase = SaseClient()
    projects = sase.projects()
    named = ForBead(bead, keep)
    project = route_for(named, projects, explicit=None)
    if isinstance(project, Refusal):
        raise BeadTaskRefused(project.code, project.message)

    with _add_lock(dry_run):
        checked = check_bead(sase_api.LocalBeads(), project, named)
        if checked.record is not None:
            locator = _existing(bob, projects, bead, checked.run_id)
            if locator:
                return AddResult("existing", locator)
        if checked.refusal:
            raise BeadTaskRefused(checked.refusal.code, checked.refusal.message)
        record = checked.record
        assert record is not None
        title = record.title if title is None else title
        check_title(bob, title)
        target, chain = choose_note(bob.capture_targets(), project, note)
        if recipe is None:
            recipe = "#plan" if record.size in ("large", "xlarge") else ""
        call = f"#for({bead}, keep=true)" if keep else f"#for:{bead}"
        block = f"{call}\n{recipe}" if recipe else call
        # Closed tasks keep their block IDs. A new run on a standing bead needs
        # a new one, even in the same note.
        block_id = f"sase-{secrets.token_hex(6)}"
        locator = f"{target.note.path}#^{block_id}"
        request = AgentRequest(
            locator=locator,
            block_id=block_id,
            digest="",
            lane="ready",
            line=None,
            blocked_reason=None,
            eligible=True,
            mode="agent" if agent else None,
            residence=target.note.path or target.route,
            parent_chain=chain,
            snapshot=TaskSnapshot(title, (), (), ()),
            flags=RequestFlags(),
            agent_links=(),
            raw={},
            sase_block=SaseBlock.for_text(block),
        )
        item = classify(
            request,
            projects=projects,
            config=config,
            visibility=VisibilityResolver(sase.repos()),
        )
        if item.refusals:
            first = item.refusals[0]
            raise BeadTaskRefused(first.code, first.message)
        if (
            item.for_bead is None
            or item.for_bead.bead_id != bead
            or item.for_bead.keep != keep
            or item.route is None
            or item.route.project.key != project.key
        ):
            raise BeadTaskRefused("invalid_recipe", "recipe changed the #for target")
        capture_task(bob, target, block_id, title, block, agent=agent, dry_run=dry_run)
        if dry_run:
            return AddResult(
                "would_create", locator, f"{title}{' #agent' if agent else ''}\n{block}"
            )
        return AddResult("created", locator)
