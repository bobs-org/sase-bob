"""Real Bob redo through the source-SASE bridge and an interrupted link write."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, cast

from e2e.harness import LINK_RE
from e2e.real_sase_close_helpers import (
    RETURN_EVIDENCE,
    RETURN_SUMMARY,
    RETURN_VERIFY,
    finish_worker_bead,
    pickup_worker_with_lifecycle,
)
from e2e.real_sase_completion import materialize_enforced_completion

FEEDBACK = "Add a short checklist for checking the repaired irrigation timer."


def _redo_command(world: Any, prior_bead: str) -> dict[str, Any]:
    proc = subprocess.run(
        [
            str(world.bob_bin),
            "agents",
            "redo",
            "--agent",
            prior_bead,
            "--expect-state",
            "review",
            "--feedback-file",
            "-",
            "--format",
            "json",
        ],
        cwd=world.root,
        env=dict(world.env),
        input=FEEDBACK,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        raise AssertionError(
            "debug bob agents redo failed: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"redo did not return JSON: {proc.stdout!r}") from exc
    if not isinstance(payload, dict) or not payload.get("ok"):
        raise AssertionError(f"redo returned an invalid response: {payload!r}")
    return {"payload": payload, "stdout": proc.stdout, "stderr": proc.stderr}


def _read_bead(world: Any, bead_id: str) -> dict[str, Any]:
    result = world.cli(
        "bead",
        "read",
        bead_id,
        "-r",
        "Inspect real redo bead lineage in the fixture store",
        "--format",
        "json",
        cwd=Path(world.project_root),
        check=True,
    )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"bead read was not JSON: {result.stdout!r}") from exc
    issue = payload.get("issue", payload) if isinstance(payload, dict) else None
    if not isinstance(issue, dict):
        raise AssertionError(f"bead read omitted issue data: {payload!r}")
    return issue


def _beads_with_ref(world: Any, external_ref: str) -> list[Any]:
    """Read full issue records from a fresh real SASE store view."""
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(
        cwd=Path(world.project_root),
        no_push=True,
        mutation_origin="machine",
        operation_context=world._operation_context,
    ) as mutation:
        return [
            issue
            for issue in mutation.project.list_issues()
            if issue.external_ref == external_ref
        ]


def _request_for_generation(world: Any, generation: int) -> Any:
    found = [
        request for request in world.requests() if request.generation == generation
    ]
    if len(found) != 1:
        raise AssertionError(f"generation {generation} has {len(found)} requests")
    return found[0]


def _tick(world: Any, label: str) -> dict[str, Any]:
    result = world.tick()
    if result.errors:
        raise AssertionError(f"{label} tick failed: {result.errors}")
    return cast(dict[str, Any], result.to_json())


def run_redo_proofs(world: Any) -> dict[str, Any]:
    """Prove redo identity, lineage recovery, forward progress, and replay."""
    initial = world.fixture_report()
    prior_id = str(initial["bead_id"])
    prior_request = _request_for_generation(world, 1)
    if not prior_request.enforced or not prior_request.gate_request_id:
        raise AssertionError("redo setup needs an enforced, gated generation")

    first_launch = world.answer_launch(str(prior_request.gate_request_id))
    if getattr(first_launch, "status", "") != "ok":
        raise AssertionError(f"generation 1 Launch answer failed: {first_launch}")
    pickup_worker_with_lifecycle(world, prior_id)
    first_finish = finish_worker_bead(world, prior_id)
    first_completion = materialize_enforced_completion(
        world,
        prior_id,
        timestamp="20261215172001",
        finalizer_status="success",
    )
    if first_finish["status"] != "closed" or first_completion["verdict"] != "settled":
        raise AssertionError("generation 1 did not finish as a settled return")
    first_review_ticks = [_tick(world, "generation 1 review") for _ in range(2)]

    prior_note_before = world.bob().show_agent(prior_id)
    if prior_note_before.state != "review" or not prior_note_before.terminal:
        raise AssertionError(
            f"generation 1 is not terminal Review: {prior_note_before.raw}"
        )
    if prior_note_before.outcome != "done":
        raise AssertionError("generation 1 lost its completed outcome before redo")
    if (
        prior_note_before.summary != RETURN_SUMMARY
        or prior_note_before.verify != RETURN_VERIFY
        or prior_note_before.evidence_items != (RETURN_EVIDENCE,)
    ):
        raise AssertionError(
            "generation 1's Bob note does not contain its exact return"
        )
    timeline_before = prior_note_before.raw.get("timeline")
    if not isinstance(timeline_before, list) or not timeline_before:
        raise AssertionError("generation 1 has no Bob timeline to preserve")

    redo_first = _redo_command(world, prior_id)
    first_change = redo_first["payload"].get("change_request")
    if not isinstance(first_change, dict) or not first_change.get("id"):
        raise AssertionError(f"redo omitted its change request: {redo_first}")
    change_id = str(first_change["id"])
    if first_change.get("feedback") != FEEDBACK:
        raise AssertionError("Bob did not retain the exact requested feedback")

    redo_retry = _redo_command(world, prior_id)
    retry_change = redo_retry["payload"].get("change_request")
    if (
        redo_retry["payload"].get("changed") is not False
        or not isinstance(retry_change, dict)
        or retry_change.get("id") != change_id
    ):
        raise AssertionError(f"exact redo retry changed its identity: {redo_retry}")

    # Interrupt precisely after the real create call and before the Rust link
    # binding. The bead event is already visible, but no claim may adopt it.
    from sase.bead.project import BeadProject

    real_add_link = BeadProject.add_link
    interrupted: list[tuple[str, str, str, str]] = []

    def interrupt_link(
        project: Any,
        issue_id: str,
        target_ref: str,
        relation: str,
        description: str,
        *,
        origin: str = "manual",
    ) -> Any:
        if relation == "derives-from":
            interrupted.append((issue_id, target_ref, relation, origin))
            raise RuntimeError("fixture interruption before derived link write")
        return real_add_link(
            project,
            issue_id,
            target_ref,
            relation,
            description,
            origin=origin,
        )

    BeadProject.add_link = interrupt_link
    try:
        interrupted_tick = _tick(world, "interrupted redo draft")
    finally:
        BeadProject.add_link = real_add_link
    if len(interrupted) != 1:
        raise AssertionError(f"did not observe one interrupted link: {interrupted}")

    reserved = _request_for_generation(world, 2)
    if (
        reserved.state.value != "reserved"
        or reserved.redo_change_id != change_id
        or reserved.bead_id is not None
    ):
        raise AssertionError(
            "an interrupted redo was claimed or detached from its change ID: "
            f"{reserved}"
        )
    draft_matches = _beads_with_ref(world, reserved.external_ref)
    if len(draft_matches) != 1:
        raise AssertionError(f"interrupted create left {len(draft_matches)} beads")
    next_id = draft_matches[0].id
    if interrupted[0] != (
        next_id,
        f"bead:{prior_id}",
        "derives-from",
        "derived",
    ):
        raise AssertionError(
            f"interrupted bridge link used invalid identity: {interrupted}"
        )
    orphan = _read_bead(world, next_id)
    if any(link.get("relation") == "derives-from" for link in orphan.get("links", [])):
        raise AssertionError("interruption unexpectedly wrote the lineage link")

    # Reopen the durable stores and retry the same request. The bridge must
    # resolve N, repair N+1's canonical edge, and only then let Bob bind it.
    world.close()
    world.reopen()
    real_add_link = BeadProject.add_link
    link_writes: list[tuple[str, str, str, str]] = []

    def record_link(
        project: Any,
        issue_id: str,
        target_ref: str,
        relation: str,
        description: str,
        *,
        origin: str = "manual",
    ) -> Any:
        if relation == "derives-from":
            link_writes.append((issue_id, target_ref, relation, origin))
        return real_add_link(
            project,
            issue_id,
            target_ref,
            relation,
            description,
            origin=origin,
        )

    BeadProject.add_link = record_link
    try:
        recovered_tick = _tick(world, "redo lineage recovery")
    finally:
        BeadProject.add_link = real_add_link
    if link_writes != [(next_id, f"bead:{prior_id}", "derives-from", "derived")]:
        raise AssertionError(f"redo wrote an invalid lineage edge: {link_writes}")

    next_request = _request_for_generation(world, 2)
    if (
        next_request.bead_id != next_id
        or next_request.redo_change_id != change_id
        or not next_request.enforced
        or next_request.anchor != prior_request.anchor
    ):
        raise AssertionError(
            f"redo generation did not recover correctly: {next_request}"
        )
    linked = _read_bead(world, next_id)
    edges = [
        link
        for link in linked.get("links", [])
        if link.get("relation") == "derives-from"
    ]
    if len(edges) != 1 or edges[0].get("target_ref") != f"bead:{prior_id}":
        raise AssertionError(f"fresh bead read omitted canonical lineage: {edges}")
    if edges[0].get("origin") != "derived":
        raise AssertionError(f"lineage origin is not supported: {edges[0]}")
    if not linked.get("close_requires_return"):
        raise AssertionError("redo generation lost its enforced return stamp")
    if "Requested changes" not in str(linked.get("description", "")):
        raise AssertionError("redo description omitted its Requested changes section")
    feedback_section = str(linked.get("description", "")).split(
        "Requested changes", maxsplit=1
    )[-1]
    if f"```text\n{FEEDBACK}\n```" not in feedback_section:
        raise AssertionError("redo feedback was not quoted into the new bead")

    # Gates precede reactions in a tick, so the next pass presents N+1's real
    # Launch gate under the fixture's current gate authority.
    gate_tick = _tick(world, "redo launch gate")
    next_request = _request_for_generation(world, 2)
    if not next_request.gate_request_id:
        raise AssertionError("redo generation did not receive a launch gate")
    if world.gates.state(next_request.gate_request_id) != "pending":
        raise AssertionError("redo generation's Launch gate is not pending")
    second_launch = world.answer_launch(next_request.gate_request_id)
    if getattr(second_launch, "status", "") != "ok":
        raise AssertionError(f"generation 2 Launch answer failed: {second_launch}")
    second_pickup = pickup_worker_with_lifecycle(world, next_id)
    second_finish = finish_worker_bead(world, next_id)
    second_completion = materialize_enforced_completion(
        world,
        next_id,
        timestamp="20261215173001",
        finalizer_status="success",
    )
    if second_finish["status"] != "closed" or second_completion["verdict"] != "settled":
        raise AssertionError("generation 2 did not finish as a settled return")
    for key in ("worker_checkout", "worker_artifacts"):
        if not Path(second_pickup[key]).resolve().is_relative_to(world.root.resolve()):
            raise AssertionError(f"generation 2 {key} escaped the fixture sandbox")
    next_review_ticks = [_tick(world, "generation 2 review") for _ in range(2)]

    # Replay from reopened durable state after N+1 has settled. The same
    # change ID must remain attached to one N+1 and can never mint N+2.
    world.close()
    world.reopen()
    replay_ticks = [_tick(world, "redo replay") for _ in range(2)]
    requests = world.requests()
    if len(requests) != 2 or sorted(request.generation for request in requests) != [
        1,
        2,
    ]:
        raise AssertionError(f"redo replay created an extra request: {requests}")
    prior_after = _request_for_generation(world, 1)
    next_after = _request_for_generation(world, 2)
    if prior_after.state.value != "review" or next_after.state.value != "review":
        raise AssertionError(
            f"replay changed settled states: {prior_after.state}, {next_after.state}"
        )
    if next_after.redo_change_id != change_id:
        raise AssertionError("replay changed the generation's change request ID")

    prior_note_after = world.bob().show_agent(prior_id)
    next_note = world.bob().show_agent(next_id)
    if prior_note_after.state != "review" or prior_note_after.outcome != "done":
        raise AssertionError("redo overwrote generation 1's terminal result")
    for key in (
        "state",
        "outcome",
        "summary",
        "verify",
        "evidence",
        "evidence_items",
        "no_evidence",
    ):
        if prior_note_after.raw.get(key) != prior_note_before.raw.get(key):
            raise AssertionError(f"generation 1's {key} changed during redo")
    after_change = prior_note_after.raw.get("change_request")
    if not isinstance(after_change, dict) or after_change.get("id") != change_id:
        raise AssertionError("generation 1 lost Bob's original change request")
    if prior_note_after.next != next_id:
        raise AssertionError("generation 1 does not point to its unique successor")
    timeline_after = prior_note_after.raw.get("timeline")
    if (
        not isinstance(timeline_after, list)
        or timeline_after[: len(timeline_before)] != timeline_before
        or len(timeline_after) != len(timeline_before) + 1
        or timeline_after[-1].get("text") != "change requested"
    ):
        raise AssertionError("generation 1's Bob timeline was not preserved")
    if (
        next_note.state != "review"
        or next_note.outcome != "done"
        or next_note.summary != RETURN_SUMMARY
        or next_note.verify != RETURN_VERIFY
        or next_note.evidence_items != (RETURN_EVIDENCE,)
    ):
        raise AssertionError("generation 2 did not complete with its real return")

    prior_bead = world.beads.bead(world.project.key, prior_id)
    next_bead = world.beads.bead(world.project.key, next_id)
    if (
        prior_bead is None
        or not prior_bead.closed_done
        or prior_bead.return_record is None
        or prior_bead.return_record.summary != RETURN_SUMMARY
        or prior_bead.return_record.verify != RETURN_VERIFY
        or prior_bead.return_record.evidence != (RETURN_EVIDENCE,)
    ):
        raise AssertionError("generation 1's closed bead lost its exact return")
    if (
        next_bead is None
        or not next_bead.closed_done
        or next_bead.return_record is None
        or next_bead.return_record.summary != RETURN_SUMMARY
    ):
        raise AssertionError("generation 2 did not close with its return")
    markdown = world.read_note()
    links = list(LINK_RE.finditer(markdown))
    if len(links) != 1 or links[0].group("bead") != next_id:
        raise AssertionError(f"anchored task does not have one N+1 link: {markdown}")
    if f"^{prior_request.block_id}" not in markdown:
        raise AssertionError("redo moved the task away from its original anchor")

    beads = world.beads.issues(world.project.key)
    if len(beads) != 2 or sum(bead.get("id") == next_id for bead in beads) != 1:
        raise AssertionError(f"redo created another generation bead: {beads}")
    if len(world.submit_attempts) != 2:
        raise AssertionError(
            f"expected one submit per generation: {world.submit_attempts}"
        )
    if [row["bead_id"] for row in world.submit_attempts] != [prior_id, next_id]:
        raise AssertionError(f"redo submit sequence drifted: {world.submit_attempts}")
    world.assert_paths_isolated()

    return {
        "prior": {
            "request_id": prior_request.request_id,
            "bead_id": prior_id,
            "state": prior_after.state.value,
            "anchor": prior_request.anchor,
            "return": {
                "summary": prior_bead.return_record.summary,
                "verify": prior_bead.return_record.verify,
                "evidence": list(prior_bead.return_record.evidence),
            },
            "next": prior_note_after.next,
            "timeline_length": len(timeline_after),
        },
        "redo": {
            "change_request_id": change_id,
            "feedback": FEEDBACK,
            "first_changed": redo_first["payload"].get("changed"),
            "retry_changed": redo_retry["payload"].get("changed"),
            "reserved_state_after_interrupt": reserved.state.value,
            "interrupted_write": list(interrupted[0]),
            "recovered_link_write": list(link_writes[0]),
            "request_id": next_after.request_id,
            "bead_id": next_id,
            "generation": next_after.generation,
            "state": next_after.state.value,
            "enforced": next_after.enforced,
            "anchor": next_after.anchor,
            "link": edges[0],
            "return": {
                "summary": next_bead.return_record.summary,
                "verify": next_bead.return_record.verify,
                "evidence": list(next_bead.return_record.evidence),
            },
            "bob_note_state": next_note.state,
        },
        "ticks": {
            "prior_review": first_review_ticks,
            "interrupted": interrupted_tick,
            "recovered": recovered_tick,
            "gate": gate_tick,
            "next_review": next_review_ticks,
            "replay": replay_ticks,
        },
        "task_link_count": len(links),
        "submit_attempts": world.submit_attempts,
        "resolved_paths": [str(path) for path in world.resolved_write_paths()],
    }


__all__ = ["run_redo_proofs"]
