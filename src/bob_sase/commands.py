"""Run and print ``sase bob`` bridge and dispatch commands.

:mod:`bob_sase.cli` stays cheap to import and hands these commands here.
Commands print text by default or one JSON object with ``-f json``
(``schema_version: 1``; see ``docs/commands.md``), except dispatch handoff,
which always prints its counts-only JSON contract. A failure prints
``error:``/``hint:`` lines on stderr, or a JSON ``ok: false`` envelope with
``-f json``.

Exit codes: ``0`` done; ``1`` a problem on this host (bob or sase missing,
a timeout, an unreadable answer, or a per-agent refresh error); ``2`` a
refusal (no such agent, or bob refused the bind). ``answer`` exits with bob's
own code when bob refuses.
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
import unicodedata
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, TextIO
from unittest.mock import patch

from bob_sase import run_home
from bob_sase.answer import AnswerReport, ReturnNotRecorded, answer_bead
from bob_sase.bead_task import BeadTaskRefused
from bob_sase.bob_client import BobClient
from bob_sase.bridge import (
    AgentNotFoundError,
    BindReport,
    RefreshReport,
    bind_agent,
    refresh,
)
from bob_sase.claim import ClaimResult, ClaimSource, claim_for_running_agent
from bob_sase.config import BobSaseConfig
from bob_sase.errors import BobAgentsUnavailableError, BobCommandError, BobSaseError
from bob_sase.harvest import DispatchStatus, pause_dispatch, resume_dispatch
from bob_sase.linked_copies import LinkedCopy
from bob_sase.linked_section import render_linked_tasks
from bob_sase.linked_tasks import LinkedTaskFinder, LinkedTasks
from bob_sase.mail import mail_json, mail_text, read_mail
from bob_sase.mirror import (
    HOLD_MESSAGES,
    MirrorPolicy,
    instruction_sources,
    mirror_digest,
    render_instructions,
    render_task_mirror,
    unreadable_instructions,
)
from bob_sase.models import AgentRequest, TaskWait, owner_of
from bob_sase.relink import RelinkReport, relink_notes
from bob_sase.sase_api import Admission, LocalBeads, read_bob_beads, stats_timezone
from bob_sase.sase_client import SaseClient, SaseError, SaseProject
from bob_sase.scan import (
    Refusal,
    Route,
    ScanItem,
    ScanReport,
    qualify_exposure,
    retired_tag_refusal,
    route_request,
    scan,
    stopping_json,
    task_refusals,
    wait_refusal,
)
from bob_sase.start_times import StartTimes
from bob_sase.stats import collect_stats, stats_text
from bob_sase.task_types import mode_size, request_tag_mode
from bob_sase.visibility import (
    StoreVisibility,
    VisibilityResolver,
    dispatch_mode,
)
from bob_sase.waits import (
    MACHINE_TO_PICK,
    early_start_note,
    stopping_line,
    stopping_text,
    unfinished,
)

if TYPE_CHECKING:
    from bob_sase.for_bead import CheckedBead, ForBead, NamedBeads
    from bob_sase.sase_api import TaskSwarmPlanFacts
    from bob_sase.sase_block import ResolvedSaseBlock

COMMANDS_SCHEMA_VERSION: Final = 1
#: `sase bob mirror` warns past this many characters of inherited instructions.
INSTRUCTIONS_WARN_CHARS: Final = 1000
TITLE_WIDTH: Final = 44
_AREA_SENTINEL: Final = "SASE_PRIVATE_SENTINEL_SYNTHETIC"


def run_add(
    bead: str,
    title: str | None,
    *,
    agent: bool,
    dry_run: bool,
    keep: bool,
    note: str | None,
    recipe: str | None,
    fmt: str,
    config: BobSaseConfig,
    out: TextIO,
    err: TextIO,
) -> int:
    """Find or create a task for a bead, printing the task's locator either way."""
    from bob_sase.add import add_task

    try:
        result = add_task(
            bead,
            title,
            agent=agent,
            dry_run=dry_run,
            keep=keep,
            note=note,
            recipe=recipe,
            config=config,
        )
    except BobSaseError as exc:
        return _fail("add", exc, fmt, out, err)
    if fmt == "json":
        _dump(
            {
                "schema_version": COMMANDS_SCHEMA_VERSION,
                "command": "add",
                "ok": True,
                "bead": bead,
                "action": result.action,
                "locator": result.locator,
                "preview": result.preview,
            },
            out,
        )
    else:
        action = {
            "created": "Created",
            "would_create": "Would create",
            "existing": "Existing",
        }
        out.write(f"{action[result.action]} {result.locator} for {bead}\n")
        if result.preview is not None:
            out.write(f"{result.preview}\n")
    return 0


# --------------------------------------------------------------------------- #
# answer
# --------------------------------------------------------------------------- #

#: What each ``bob questions answer`` action reads like.
_ANSWER_LINES: Final[Mapping[str, str]] = {
    "answered": "answered the Bob task",
    "replaced": "replaced the answer on the Bob task",
    "unchanged": "the Bob task already has this answer",
}


def run_answer(
    bead_id: str,
    text: str,
    *,
    notes: Sequence[str],
    evidence: Sequence[str],
    replace: str | None,
    fmt: str,
    config: BobSaseConfig,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    """Answer a question bead's task and record its return.

    Neither output repeats the answer.
    """
    try:
        report = answer_bead(
            bead_id,
            text,
            bob=BobClient(config.bob_bin, env=env),
            sase=SaseClient(env=env),
            notes=notes,
            evidence=evidence,
            replace=replace,
            env=env,
        )
    except BobCommandError as exc:
        # bob's refusals pass through with its own exit code.
        refused = exc.returncode if exc.error_code is not None else None
        return _fail("answer", exc, fmt, out, err, code=refused)
    except BobSaseError as exc:
        return _fail("answer", exc, fmt, out, err)
    if fmt == "json":
        _dump(_answer_json(report), out)
    else:
        out.write(
            f"✓ {_ANSWER_LINES[report.result.action]}\n"
            f"✓ recorded the return on {report.bead_id}; close it as usual\n"
        )
    return 0


def _answer_json(report: AnswerReport) -> dict[str, Any]:
    result = report.result
    return {
        "schema_version": COMMANDS_SCHEMA_VERSION,
        "command": "answer",
        "ok": True,
        "bead": report.bead_id,
        "changed": result.changed,
        "action": result.action,
        "question": {
            "locator": result.locator,
            "state": result.question.state,
            "signer": result.question.signer,
            "stamp": result.question.stamp,
            "digest": result.question.digest,
        },
    }


# --------------------------------------------------------------------------- #
# mail
# --------------------------------------------------------------------------- #


def run_mail(
    bead_id: str,
    *,
    fmt: str,
    config: BobSaseConfig,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    """Print the emails a bead's task links. Read-only.

    An email bob could not read is reported in its place, and still exits 0.
    """
    try:
        report = read_mail(bead_id, bob=BobClient(config.bob_bin, env=env))
    except BobSaseError as exc:
        return _fail("mail", exc, fmt, out, err)
    if fmt == "json":
        _dump(
            {
                "schema_version": COMMANDS_SCHEMA_VERSION,
                "command": "mail",
                "ok": True,
                "bead": report.bead_id,
                "mail": mail_json(report.mail),
            },
            out,
        )
    else:
        out.write(mail_text(report.mail))
    return 0


# --------------------------------------------------------------------------- #
# stats
# --------------------------------------------------------------------------- #


def run_stats(
    days: tuple[date, date] | None,
    *,
    fmt: str,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    """Count ``bob`` beads opened and closed on ``days`` (yesterday). Read-only.

    A partial result still exits 0: its ``status`` is what a caller checks.
    """
    try:
        zone = stats_timezone()
        projects = SaseClient(env=env).projects()
        if not projects:
            # Zero projects would print a complete zero for a host that knows none.
            raise SaseError(
                "sase lists no enabled project",
                hint="run `sase project list` on this host",
            )
    except BobSaseError as exc:
        return _fail("stats", exc, fmt, out, err)
    if days is None:
        yesterday = datetime.now(zone).date() - timedelta(days=1)
        days = (yesterday, yesterday)
    stats = collect_stats(
        [(project.key, project.name) for project in projects],
        *days,
        zone=zone,
        read=read_bob_beads,
    )
    if fmt == "json":
        _dump(stats.to_json(), out)
    else:
        out.write(stats_text(stats))
    return 0


# --------------------------------------------------------------------------- #
# bind
# --------------------------------------------------------------------------- #


def run_bind(
    locator: str,
    agent: str,
    *,
    run: str | None,
    fmt: str,
    config: BobSaseConfig,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    bob = BobClient(config.bob_bin, env=env)
    sase = SaseClient(env=env)
    try:
        report = bind_agent(
            locator,
            agent,
            bob=bob,
            sase=sase,
            run=run,
            evidence_enabled=config.evidence_links.enabled,
        )
    except BobSaseError as exc:
        return _fail("bind", exc, fmt, out, err)
    if fmt == "json":
        _dump(_bind_json(report), out)
    else:
        _print_bind(report, out)
    return 0


def _bind_json(report: BindReport) -> dict[str, Any]:
    agent, bind, record = report.agent, report.bind, report.record
    return {
        "schema_version": COMMANDS_SCHEMA_VERSION,
        "command": "bind",
        "ok": True,
        "agent": {
            "name": agent.name,
            "run": agent.run,
            "status": agent.status,
            "phase": agent.phase,
            "project": agent.project,
            "model": agent.model,
            "started_at": agent.started_at,
        },
        "bind": {
            "changed": bind.changed,
            "task": bind.task,
            "stem": bind.agent.stem,
            "path": bind.agent.path,
            "link": bind.link,
            "replaced": bind.replaced,
            "lane_before": bind.lane_before,
            "lane": bind.lane,
            "lane_raised": bind.lane_raised,
            "block_id": bind.block_id,
            "block_id_minted": bind.block_id_minted,
            "work_log": bind.work_log,
        },
        "record": None
        if record is None
        else {
            "state": record.state,
            "state_before": record.state_before,
            "event": record.event,
            "changed": record.changed,
        },
    }


def _print_bind(report: BindReport, out: TextIO) -> None:
    agent, bind = report.agent, report.bind
    note = bind.agent.path or f"agents/…/{bind.agent.stem}.md"
    verb = "Bound" if bind.changed else "Already bound:"
    out.write(f"{verb} {agent.name} (run {agent.run or '—'}) to {bind.task}\n")
    out.write(f"  note   {note}\n")
    if bind.replaced:
        out.write(f"  link   replaced {bind.replaced}\n")
    if bind.lane_raised:
        out.write(f"  lane   {bind.lane_before} -> {bind.lane}\n")
    if bind.block_id_minted and bind.block_id:
        out.write(f"  id     minted ^{bind.block_id}\n")
    if report.record is not None:
        record = report.record
        out.write(f"  state  {record.state} · {record.event}\n")
    elif report.still_running:
        out.write(
            f"  state  running ({agent.status}) · run `sase bob refresh` after it "
            "finishes to record its end\n"
        )


# --------------------------------------------------------------------------- #
# claim
# --------------------------------------------------------------------------- #


def claim_exit_code(result: ClaimResult, *, if_writer: bool = False) -> int:
    """Exit code for ``sase bob claim``."""
    if result.status in ("attached", "already_attached", "dry_run"):
        return 0
    if result.status == "skipped":
        return 0 if if_writer else 2
    if result.reason == "digest_mismatch":
        return 3
    return 2


def run_claim(
    locator: str,
    *,
    mode: str = "auto",
    dry_run: bool = False,
    if_writer: bool = False,
    source: ClaimSource = "cli",
    fmt: str,
    config: BobSaseConfig,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    try:
        result = claim_for_running_agent(
            locator,
            source=source,
            mode=mode,
            dry_run=dry_run,
            env=env,
            config=config,
        )
    except BobSaseError as exc:
        if isinstance(exc, BobCommandError) and not isinstance(
            exc, BobAgentsUnavailableError
        ):
            safe = BobCommandError(
                f"bob command failed (exit {exc.returncode})"
                + (f" [{exc.error_code}]" if exc.error_code else ""),
                argv=exc.argv,
                returncode=exc.returncode,
                hint=exc.hint,
            )
            return _fail("claim", safe, fmt, out, err)
        return _fail("claim", exc, fmt, out, err)

    code = claim_exit_code(result, if_writer=if_writer)
    if fmt == "json":
        _dump(
            {
                "schema_version": COMMANDS_SCHEMA_VERSION,
                "command": "claim",
                "ok": code == 0,
                **result.to_json(),
            },
            out,
        )
    else:
        _print_claim(result, code=code, out=out, err=err)
    return code


def _print_claim(result: ClaimResult, *, code: int, out: TextIO, err: TextIO) -> None:
    glyph = _VISIBILITY_GLYPHS.get(result.visibility or "", "")
    dest = f" · {result.project} {glyph}".rstrip() if result.project else ""
    if result.status == "attached":
        out.write(
            f"Attached {result.worker_agent} to {result.bead_id} "
            f"(mode {result.mode}{dest})\n"
        )
        if result.note_stem:
            out.write(f"  note   agents/…/{result.note_stem}.md\n")
        _print_early_start(result, out)
        if result.notice:
            out.write(f"\n{result.notice}\n")
        if result.delivery_instructions:
            out.write(f"\n{result.delivery_instructions}\n")
        return
    if result.status == "already_attached":
        out.write(
            f"Already attached {result.worker_agent} to {result.bead_id} "
            f"(mode {result.mode}{dest})\n"
        )
        if result.delivery_instructions:
            out.write(f"\n{result.delivery_instructions}\n")
        return
    if result.status == "dry_run":
        if result.bead_id and result.reason == "already_attached":
            out.write(
                f"Dry run: already attached to {result.bead_id} "
                f"(mode {result.mode}{dest})\n"
            )
        elif result.bead_id:
            out.write(
                f"Dry run: would attach {result.worker_agent} to {result.bead_id} "
                f"(mode {result.mode}{dest})\n"
            )
        else:
            out.write(
                f"Dry run: would attach {result.worker_agent} "
                f"(mode {result.mode}{dest})\n"
            )
            _print_early_start(result, out)
        return
    if result.status == "skipped":
        target = out if code == 0 else err
        label = "Skipped" if code == 0 else f"skipped ({result.reason})"
        target.write(f"{label}: {result.message or result.reason}\n")
        return
    err.write(f"error ({result.reason}): {result.message or result.reason}\n")
    if result.hint:
        err.write(f"hint: {result.hint}\n")


def _print_early_start(result: ClaimResult, out: TextIO) -> None:
    if result.waits:
        note = early_start_note(result.waits)
        out.write(f"  waits  the task {note}; a claim starts it anyway\n")


# --------------------------------------------------------------------------- #
# refresh
# --------------------------------------------------------------------------- #


def run_refresh(
    names: Sequence[str],
    *,
    fmt: str,
    config: BobSaseConfig,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    bob = BobClient(config.bob_bin, env=env)
    sase = SaseClient(env=env)
    try:
        report = refresh(
            names,
            bob=bob,
            sase=sase,
            env=env,
            evidence_enabled=config.evidence_links.enabled,
        )
    except BobSaseError as exc:
        return _fail("refresh", exc, fmt, out, err)
    if fmt == "json":
        _dump(_refresh_json(report), out)
    else:
        _print_refresh(report, out)
    return 0 if report.ok else 1


def _refresh_json(report: RefreshReport) -> dict[str, Any]:
    return {
        "schema_version": COMMANDS_SCHEMA_VERSION,
        "command": "refresh",
        "ok": report.ok,
        "host": report.host,
        "counts": {
            action: report.count(action)
            for action in ("updated", "running", "skipped", "error")
        },
        "agents": [
            {
                "stem": item.stem,
                "agent": item.agent,
                "run": item.run,
                "host": item.host,
                "state_before": item.state_before,
                "state": item.state,
                "action": item.action,
                "reason": item.reason,
                "hint": item.hint,
                "sase_status": item.sase_status,
            }
            for item in report.items
        ],
        "unmatched": list(report.unmatched),
    }


_ACTION_GLYPHS: Final = {"updated": "✓", "running": "●", "skipped": "·", "error": "✗"}


def _print_refresh(report: RefreshReport, out: TextIO) -> None:
    out.write(
        f"Refreshing agent notes on {report.host} (only agents this host can see).\n"
    )
    if not report.items:
        out.write("No agent notes are waiting on a return.\n")
    width = max((len(item.stem) for item in report.items), default=0)
    for item in report.items:
        glyph = _ACTION_GLYPHS[item.action]
        if item.action == "updated":
            change = f"{item.state_before} -> {item.state}"
        else:
            change = item.state
        out.write(f"{glyph} {item.stem.ljust(width)}  {change} · {item.reason}\n")
        if item.hint and item.action in ("updated", "skipped", "error"):
            out.write(f"  {' ' * width}  hint: {item.hint}\n")
    for name in report.unmatched:
        out.write(f"✗ {name}: no agent note for this agent\n")
    counts = [
        f"{report.count('updated')} updated",
        f"{report.count('running')} still running",
        f"{report.count('skipped')} skipped",
    ]
    if report.count("error"):
        counts.append(f"{report.count('error')} failed")
    out.write("\n" + " · ".join(counts) + "\n")


# --------------------------------------------------------------------------- #
# evidence relink
# --------------------------------------------------------------------------- #


def run_evidence_relink(
    agent: str | None,
    *,
    all_notes: bool,
    dry_run: bool,
    fmt: str,
    config: BobSaseConfig,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    """Re-resolve stored evidence and rewrite only link suffixes.

    ``agent`` relinks one note; ``all_notes`` relinks every note ``list``
    returns. With ``dry_run``, print the per-note diff and write nothing.
    """
    if not config.evidence_links.enabled:
        return _fail(
            "evidence relink",
            BobSaseError(
                "host-resolved evidence links are disabled",
                hint="set bob_sase.evidence_links.enabled: true in your sase.yml",
            ),
            fmt,
            out,
            err,
        )
    bob = BobClient(config.bob_bin, env=env)
    sase = SaseClient(env=env)
    if bob.agents_relink_help() is None:
        return _fail(
            "evidence relink",
            BobSaseError(
                "this bob has no `bob agents relink` verb",
                hint="wait for the daily bob-cli train past note-links, "
                "or build bob from the bob-cli checkout's main",
            ),
            fmt,
            out,
            err,
        )
    try:
        report = relink_notes(
            bob=bob,
            sase=sase,
            env=env,
            stems=None if all_notes else [agent or ""],
            dry_run=dry_run,
        )
    except BobSaseError as exc:
        return _fail("evidence relink", exc, fmt, out, err)
    if fmt == "json":
        _dump(_relink_json(report, dry_run), out)
    else:
        _print_relink(report, out)
    return 0


def _relink_json(report: RelinkReport, dry_run: bool) -> dict[str, Any]:
    return {
        "schema_version": COMMANDS_SCHEMA_VERSION,
        "command": "evidence relink",
        "ok": True,
        "dry_run": dry_run,
        "notes": [
            {
                "stem": item.stem,
                "status": item.status,
                "reason": item.reason,
                "changed_indexes": list(item.changed_indexes),
                "skipped": list(item.skipped),
                "warnings": list(item.warnings),
            }
            for item in report.notes
        ],
    }


_RELINK_GLYPHS: Final = {"changed": "✓", "unchanged": "=", "skipped": "·"}


def _print_relink(report: RelinkReport, out: TextIO) -> None:
    if report.dry_run:
        out.write("Relink dry run: resolving stored evidence, writing nothing.\n")
    if not report.notes:
        out.write("No agent notes to relink.\n")
        return
    width = max((len(item.stem) for item in report.notes), default=0)
    for item in report.notes:
        glyph = _RELINK_GLYPHS[item.status]
        if item.status == "changed":
            indexes = ", ".join(str(index) for index in item.changed_indexes)
            detail = (
                f"relinked items {indexes}"
                if not report.dry_run
                else f"would relink items {indexes}"
            )
        elif item.status == "unchanged":
            detail = "already up to date"
        else:
            detail = f"skipped: {item.reason}"
        out.write(f"{glyph} {item.stem.ljust(width)}  {detail}\n")
        for skipped in item.skipped:
            out.write(f"  {' ' * width}  bob skipped item {skipped}\n")
        for warning in item.warnings:
            out.write(f"  {' ' * width}  bob warning: {warning}\n")
    changed = sum(1 for item in report.notes if item.status == "changed")
    skipped = sum(1 for item in report.notes if item.status == "skipped")
    out.write(f"\n{changed} relinked · {skipped} skipped\n")


# --------------------------------------------------------------------------- #
# scan --dry-run
# --------------------------------------------------------------------------- #


def run_scan(
    *,
    fmt: str,
    config: BobSaseConfig,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    bob = BobClient(config.bob_bin, env=env)
    sase = SaseClient(env=env)
    try:
        requests = bob.requests()
        projects = sase.projects() if requests.requests else ()
        repos = sase.repos() if requests.requests else ()
    except BobSaseError as exc:
        return _fail("scan", exc, fmt, out, err)
    resolver = VisibilityResolver(repos, env=env)
    report = scan(
        requests.requests,
        projects=projects,
        config=config,
        visibility=resolver,
        warnings=(*config.issues, *requests.warnings),
        beads=LocalBeads(),
    )
    if fmt == "json":
        _dump(report.to_json(), out)
    else:
        _print_scan(report, out)
    return 0


def _route_cell(item: ScanItem) -> str:
    if item.route is None:
        return "—"
    glyph = item.store.glyph if item.store is not None else "🌐"
    return f"{glyph} {item.route.project.name}"


def _reason_cell(item: ScanItem) -> str:
    if item.waiting:
        return " · ".join(_held_lines(item.request))
    if not item.refusals:
        if item.requires_cmdsub_gate:
            return "✓ would launch · $(...) gate"
        if item.swarm_asks:
            return "✓ would launch · asks first"
        return "✓ would launch"
    first = item.refusals[0].message
    more = len(item.refusals) - 1
    return f"{first} (+{more} more)" if more else first


def _held_lines(request: AgentRequest) -> list[str]:
    """Why the task's tag stays where it is: its last run, then other tasks."""
    lines = []
    if request.stopping_runs:
        lines.append(f"⧗ {stopping_line(request.stopping_runs)}")
    if unfinished(request.waits_for):
        lines.append(_waits_text(request.waits_for))
    return lines


def _waits_text(waits: Sequence[TaskWait]) -> str:
    """Everything that still holds the task, most urgent first, with bob's codes."""
    return "⧗ after " + ", ".join(
        f"“{_truncate(wait.title, TITLE_WIDTH)}” "
        f"({wait.state.replace('_', ' ')}: {wait.reason})"
        for wait in unfinished(waits)
    )


def _mode_cell(item: ScanItem) -> str:
    """The derived dispatch mode for ``sase``-block tasks, else the Bob tag."""
    if item.sase_block_digest is not None and item.effective_mode is not None:
        base = item.effective_mode
    else:
        base = item.request.mode or "—"
    if item.swarm_agent_count is not None:
        return f"{base} · {item.swarm_agent_count} agents"
    return base


def _machine_cell(item: ScanItem) -> str:
    if item.request.machine.auto:
        return MACHINE_TO_PICK
    name = item.request.machine.name or item.request.machine.owner
    return name or "—"


def _print_scan(report: ScanReport, out: TextIO) -> None:
    header = ("ROUTE", "MODE", "SIZE", "TASK", "MACHINE", "REFUSAL")
    rows = [
        (
            _route_cell(item),
            _mode_cell(item),
            item.size,
            _truncate(item.request.snapshot.title, TITLE_WIDTH),
            _machine_cell(item),
            _reason_cell(item),
        )
        for item in report.items
    ]
    widths = [
        max(display_width(row[col]) for row in (header, *rows))
        for col in range(len(header))
    ]
    for row in (header, *rows):
        cells = [_pad(cell, widths[col]) for col, cell in enumerate(row[:-1])]
        out.write("  ".join([*cells, row[-1]]).rstrip() + "\n")
    for warning in report.warnings:
        out.write(f"⚠ {warning}\n")
    tagged = len(report.items)
    waiting = f"{report.waiting} waiting · " if report.waiting else ""
    out.write(
        f"\n{tagged} tagged · {report.launchable} would launch · {waiting}"
        f"{report.refused} refused · dry run: nothing was written or launched\n"
    )


# --------------------------------------------------------------------------- #
# preview
# --------------------------------------------------------------------------- #


_PREVIEW_MODES: Final = ("direct", "plan", "research")
_VISIBILITY_GLYPHS: Final = {"private": "🔒", "public": "🌐", "unknown": "?"}


def run_preview(
    *,
    task: str | None,
    note: str | None,
    line: int | None,
    fmt: str,
    config: BobSaseConfig,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    """Read one Bob task and show only routing and eligibility metadata."""
    try:
        bob = BobClient(config.bob_bin, env=env)
        request = (
            bob.request_for_task(task)
            if task is not None
            else bob.request_for_note_line(note or "", line or 0)
        )
        sase = SaseClient(env=env)
        projects, repos = sase.projects(), sase.repos()
    except (BobSaseError, ValueError):
        return _preview_failure(fmt, out, err)

    resolver = VisibilityResolver(repos, env=env)
    report = _preview_request(request, projects, resolver, config, beads=LocalBeads())
    report["request"] = _live_request(request, env, bob)
    if fmt == "json":
        _dump(report, out)
    else:
        _print_preview(report, _held_lines(request), out)
    return 0


#: ``sase``-block refusal codes about the derived mode's prerequisites: they
#: only belong on the derived mode's preview row, while block-level breakage
#: (retired tags, invalid blocks, bad overrides, bad composition) marks every row.
_MODE_PREREQUISITE_CODES: Final = frozenset(
    {
        "mode_disabled",
        "plan_enforcement_required",
        "enforcement_required",
        "enforcement_support_unavailable",
        "delegated_close_unavailable",
        "research_lookup_unavailable",
        "research_swarm_unavailable",
    }
)


def _arming_refusals(
    request: AgentRequest, refusals: Sequence[Refusal]
) -> list[Refusal]:
    """The refusals that still stand when another machine will run the task.

    A person may add ``#agent`` on any desktop, and the owner's dispatch picks it
    up. So ``wrong_machine`` alone stops nobody, as long as Bob lists that owner.
    It comes first in ``refusals``, so whatever it hid is the reason here.
    """
    machine = owner_of(request)
    named = machine.known or machine.auto
    if not named or machine.owner not in request.configured_machines:
        return list(refusals)
    return [refusal for refusal in refusals if refusal.code != "wrong_machine"]


def _preview_request(
    request: AgentRequest,
    projects: Sequence[Any],
    resolver: VisibilityResolver,
    config: BobSaseConfig,
    analyzer: Any | None = None,
    beads: NamedBeads | None = None,
    swarm_planner: Any | None = None,
) -> dict[str, Any]:
    from bob_sase.enforcement import detect_mode_capabilities
    from bob_sase.for_bead import check_bead, in_order
    from bob_sase.sase_block import decide_sase_block

    capabilities = detect_mode_capabilities(
        plan_enabled=config.enforcement.enabled and config.modes.plan,
        research_enabled=config.enforcement.enabled and config.modes.research,
    )
    decision = decide_sase_block(
        request,
        projects=projects,
        config=config,
        analyzer=analyzer,
        capabilities=capabilities,
        swarm_planner=swarm_planner,
    )
    route = decision.route
    block_refusals = list(decision.refusals)
    # The authored block's own decision: what Pass 2 derived, even when a
    # mode prerequisite refused it, so its row carries that refusal instead
    # of the bare tag's row reading as allowed.
    resolved = decision.facts
    derived = resolved.mode if resolved is not None else None
    derived_stores = tuple(resolved.output_stores) if resolved is not None else None
    route_refusal = block_refusals[0] if block_refusals and route is None else None
    endless = wait_refusal(request)
    named = resolved.for_bead if resolved is not None else None
    checked: CheckedBead | None = None
    if named is not None and route is not None and beads is not None:
        checked = check_bead(beads, route.project, named)
    mode_rows: dict[str, dict[str, Any]] = {}
    for mode in _PREVIEW_MODES:
        refusals = task_refusals(request, config, mode=mode, capabilities=capabilities)
        visibility: str | None = None
        if route is None:
            assert route_refusal is not None
            refusals.append(route_refusal)
        else:
            if resolved is not None and mode == derived and derived_stores is not None:
                store = resolver.for_stores(route.project, derived_stores)
                visibility = store.visibility
                refusals.extend(
                    qualify_exposure(
                        request,
                        route,
                        store,
                        config,
                        mode=mode,
                        stores=derived_stores,
                    )
                )
            else:
                store = resolver.for_project_mode(route.project, mode)
                visibility = store.visibility
                refusals.extend(
                    qualify_exposure(request, route, store, config, mode=mode)
                )
        if route is not None and block_refusals:
            seen = {refusal.code for refusal in refusals}
            if mode == derived:
                extra = [r for r in block_refusals if r.code not in seen]
            else:
                extra = [
                    r
                    for r in block_refusals
                    if r.code not in seen and r.code not in _MODE_PREREQUISITE_CODES
                ]
            refusals.extend(extra)
        refusals = list(in_order(refusals, checked.refusal if checked else None))
        if endless is not None:
            refusals.append(endless)
        size = (
            resolved.size
            if resolved is not None and mode == derived
            else mode_size(mode)
        )
        arming = _arming_refusals(request, refusals)
        mode_rows[mode] = {
            "allowed": not refusals,
            "tag": f"#{request_tag_mode(mode)}",
            "size": size,
            "visibility": visibility,
            "refusal": _safe_refusal(refusals[0]) if refusals else None,
            "arming": {
                "allowed": not arming,
                "refusal": _safe_refusal(arming[0]) if arming else None,
            },
        }

    selected_mode = derived or dispatch_mode(request.mode or "direct")
    selected = mode_rows.get(selected_mode, mode_rows["direct"])
    visibility = selected["visibility"]
    glyph = _VISIBILITY_GLYPHS.get(visibility, "?")
    project_name = route.project.name if route is not None else None
    if resolved is not None:
        sase_block: dict[str, Any] = {
            "present": resolved.present,
            "digest": resolved.digest,
            "mode": resolved.mode,
            "size": resolved.size,
            "output_stores": list(resolved.output_stores),
            "requires_cmdsub_gate": resolved.has_command_substitution,
        }
    else:
        sase_block = {
            "present": not request.sase_block.is_absent,
            "digest": request.sase_block.revision,
            "mode": None,
            "size": None,
            "output_stores": [],
            "requires_cmdsub_gate": False,
        }
    report: dict[str, Any] = {
        "schema_version": COMMANDS_SCHEMA_VERSION,
        "command": "preview",
        "ok": True,
        "route": None
        if route is None
        else {"project": route.project.name, "via": route.via, "note": route.note},
        "visibility": visibility,
        "visibility_glyph": glyph,
        "destination_label": (
            f"→ {project_name} {glyph}" if project_name is not None else None
        ),
        "sase_block": sase_block,
        "machine": request.machine.to_json(),
        "modes": mode_rows,
        "instructions_from": list(instruction_sources(request)),
        "waits_for": [wait.to_json() for wait in request.waits_for],
        "stopping": stopping_json(request),
    }
    if resolved is not None:
        report["model"] = _preview_model(resolved, config)
    if named is not None and checked is not None:
        report["for"] = _preview_for(named, checked)
    if decision.swarm is not None:
        report["swarm"] = _preview_swarm(
            decision.swarm,
            block_refusals=block_refusals,
            ask_over=config.swarms.ask_over,
        )
    return report


def _preview_swarm(
    swarm: TaskSwarmPlanFacts, *, block_refusals: Sequence[Refusal], ask_over: int
) -> dict[str, Any]:
    """The preview JSON ``swarm`` object (no block text, no project keys)."""
    from bob_sase.sase_block import SWARM_SETTING_CODES

    if swarm.refusal is not None:
        return {
            "agent_count": 0,
            "steps": [],
            "owner": None,
            "owner_added": False,
            "plans": False,
            "asks_first": False,
            "refusal": _safe_refusal(
                Refusal(swarm.refusal.code, swarm.refusal.message)
            ),
        }
    short = {agent.full_name: agent.name for agent in swarm.agents}
    steps: list[dict[str, Any]] = []
    for agent in swarm.agents:
        if not steps or steps[-1]["step"] != agent.step:
            steps.append({"step": agent.step, "agents": []})
        waits = [
            *(short.get(name, name) for name in agent.waits_for),
            *agent.external_waits,
        ]
        steps[-1]["agents"].append(
            {
                "name": agent.name,
                "model": agent.model,
                "waits_for": waits,
                "saves_diff": agent.saves_diff,
                "drafts_plan": agent.drafts_plan,
            }
        )
    swarm_refusal = next(
        (refusal for refusal in block_refusals if refusal.code in SWARM_SETTING_CODES),
        None,
    )
    return {
        "agent_count": len(swarm.agents),
        "steps": steps,
        "owner": swarm.owner_name,
        "owner_added": swarm.owner_added,
        "plans": swarm.plans,
        "asks_first": len(swarm.agents) > ask_over,
        "refusal": (
            _safe_refusal(swarm_refusal) if swarm_refusal is not None else None
        ),
    }


def _swarm_shown_model(agent: Mapping[str, Any]) -> str:
    """Show a model only when it differs from the agent's name."""
    model = str(agent.get("model") or "")
    name = str(agent.get("name") or "")
    return "" if model.removeprefix("@") == name.rsplit(".", 1)[-1] else model


def _swarm_joined(names: Sequence[str]) -> str:
    if len(names) < 3:
        return " and ".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _swarm_agent_role(
    agent: Mapping[str, Any], *, owner: str | None, any_saves_diff: bool, plans: bool
) -> str:
    waits = [str(item) for item in (agent.get("waits_for") or ())]
    parts = [f"waits for {_swarm_joined(waits)}"] if waits else []
    if agent.get("drafts_plan"):
        parts.append("drafts a plan")
    elif agent.get("saves_diff"):
        parts.append("saves a diff")
    if owner is not None and agent.get("name") == owner:
        if plans:
            parts.append("proposes a plan")
        elif any_saves_diff:
            parts.append("commits")
        parts.append("returns the task")
    return ", ".join(parts)


def _swarm_preview_lines(
    swarm: Mapping[str, Any],
    block: Mapping[str, Any],
    decided: Mapping[str, Any],
) -> list[str]:
    """Render the swarm table under ``sase block``."""
    steps = swarm.get("steps") or []
    rows: list[tuple[int, Mapping[str, Any]]] = [
        (int(step["step"]), agent)
        for step in steps
        for agent in (step.get("agents") or ())
    ]
    if not rows:
        refusal = decided.get("refusal") or swarm.get("refusal")
        line = "  sase block · ✗ refused"
        if isinstance(refusal, Mapping) and refusal.get("message"):
            line += f" · {refusal['message']}"
        return [line]

    owner = swarm.get("owner")
    owner_added = bool(swarm.get("owner_added"))
    any_saves_diff = any(bool(agent.get("saves_diff")) for _, agent in rows)
    labels = [
        f"{agent['name']} ◆"
        if owner_added and owner is not None and agent["name"] == owner
        else str(agent["name"])
        for _, agent in rows
    ]
    width = max(len(label) for label in labels)
    models = [_swarm_shown_model(agent) for _, agent in rows]
    model_width = max(len(model) for model in models)
    digits = len(str(rows[-1][0]))

    header = f"  sase block · swarm · {swarm.get('agent_count', len(rows))} agents"
    if block.get("requires_cmdsub_gate"):
        header += " · $(...) gate"
    if swarm.get("asks_first"):
        header += " · asks first"
    if decided.get("allowed"):
        header += " · ✓ allowed"
    lines = [header]

    current_step = 0
    for (step_num, agent), label, model in zip(rows, labels, models, strict=True):
        number = str(step_num) if step_num != current_step else ""
        current_step = step_num
        cells = [f"    {number:>{digits}}", f"{label:<{width}}"]
        if model_width:
            cells.append(f"{model:<{model_width}}")
        cells.append(
            _swarm_agent_role(
                agent,
                owner=str(owner) if owner is not None else None,
                any_saves_diff=any_saves_diff,
                plans=bool(swarm.get("plans")),
            )
        )
        lines.append("  ".join(cells).rstrip())

    if owner_added:
        owner_agent = next(
            (agent for _, agent in rows if agent.get("name") == owner),
            rows[-1][1],
        )
        loose = len(owner_agent.get("waits_for") or ())
        lines.append(f"  ◆ added by SASE, because {loose} agents finish last")

    if not decided.get("allowed"):
        refusal = decided.get("refusal") or swarm.get("refusal")
        line = "  ✗ refused"
        if isinstance(refusal, Mapping) and refusal.get("message"):
            line += f" · {refusal['message']}"
        lines.append(line)

    return lines


def _preview_for(named: ForBead, checked: CheckedBead) -> dict[str, Any]:
    """The bead that the task works on. ``title`` and ``status`` need its record."""
    from bob_sase.for_bead import for_line

    bead = checked.record
    return {
        "bead": named.bead_id,
        "title": None if bead is None else bead.title,
        "status": None if bead is None else bead.status,
        "close": named.close,
        "line": for_line(named, bead),
    }


def _preview_model(facts: ResolvedSaseBlock, config: BobSaseConfig) -> dict[str, Any]:
    """What picks the worker's model, in the order the launch applies it.

    A macro counts when its body sets the model. A model name that a macro only takes
    as an argument, such as a reviewer's, does not.
    """
    if facts.mode == "research":
        return {"source": "swarm", "value": None}
    if facts.sets_model:
        return {"source": "recipe", "value": None}
    if config.dispatch.default_model:
        return {"source": "default", "value": config.dispatch.default_model}
    return {"source": "size", "value": f"@{facts.size}"}


def _preview_model_line(model: Mapping[str, Any]) -> str:
    match model["source"]:
        case "swarm":
            return "models set by the swarm"
        case "recipe":
            return "recipe controls model"
        case "default":
            return f"default model {model['value']}"
        case _:
            return f"model {model['value']} (by size)"


def _live_request(
    request: AgentRequest, env: Mapping[str, str] | None, bob: run_home.HomeBob
) -> dict[str, str | None] | None:
    """Best effort only. Preview neither creates nor migrates a dispatch ledger."""
    from bob_sase.block_reservation import request_warning
    from bob_sase.ledger import ledger_path, readonly_ledger

    try:
        with readonly_ledger(ledger_path(env)) as ledger:
            current = run_home.own_request(ledger, bob, request) if ledger else None
            if current and not current.is_terminal:
                warning = request_warning(current)
                return {
                    "state": current.state.value,
                    "reason": warning[0] if warning else None,
                }
    except Exception:
        return None
    return None


def _print_preview(report: Mapping[str, Any], held: Sequence[str], out: TextIO) -> None:
    destination = report.get("destination_label") or "No route"
    out.write(f"{destination}\n")
    route = report.get("route")
    if isinstance(route, Mapping):
        out.write(f"  via {route['via']} from {route['note']}\n")
    machine = report.get("machine")
    if isinstance(machine, Mapping) and machine.get("auto"):
        out.write(f"  {MACHINE_TO_PICK}\n")
    elif isinstance(machine, Mapping) and machine.get("name"):
        out.write(f"  machine {machine['name']}\n")
    current = report.get("request")
    if isinstance(current, Mapping) and current.get("state") == "held":
        out.write(f"  held · {current['reason']}\n")
    elif isinstance(current, Mapping) and current.get("reason"):
        out.write(f"  request {current['state']} · {current['reason']}\n")
    block = report.get("sase_block")
    swarm = report.get("swarm")
    if isinstance(block, Mapping) and block.get("present"):
        block_mode = block.get("mode")
        decided = report["modes"].get(block_mode) if block_mode else None
        if decided is None:
            # Refused before any mode was derived: every row carries why.
            decided = report["modes"]["direct"]
            has_mode = False
        else:
            has_mode = True
        if isinstance(swarm, Mapping):
            for swarm_line in _swarm_preview_lines(swarm, block, decided):
                out.write(swarm_line + "\n")
        else:
            if not has_mode:
                line = "  sase block"
            else:
                stores = block.get("output_stores") or []
                line = (
                    f"  sase block · {block_mode} · {block.get('size')} · "
                    f"stores {','.join(str(store) for store in stores)}"
                )
                if block.get("requires_cmdsub_gate"):
                    line += " · $(...) gate"
            if decided["allowed"]:
                line += " · ✓ allowed"
            else:
                line += " · ✗ refused"
                refusal = decided["refusal"]
                if refusal:
                    line += f" · {refusal['message']}"
            out.write(line + "\n")
    named = report.get("for")
    if isinstance(named, Mapping):
        out.write(f"  {named['line']}\n")
    model = report.get("model")
    if isinstance(model, Mapping):
        out.write(f"  {_preview_model_line(model)}\n")
    if report["instructions_from"]:
        out.write(f"  instructions from {', '.join(report['instructions_from'])}\n")
    for line in held:
        out.write(f"  {line}\n")
    for mode in _PREVIEW_MODES:
        item = report["modes"][mode]
        status = "✓ allowed" if item["allowed"] else "✗ refused"
        out.write(
            f"  {item['tag']} · {item['size']} · "
            f"{item['visibility'] or 'unknown'} · {status}"
        )
        refusal = item["refusal"]
        if refusal:
            out.write(f" · {refusal['message']}")
        out.write("\n")


_PROJECT_KEY = re.compile(r"\bgh_[A-Za-z0-9_.-]+(?:__[A-Za-z0-9_.-]+)+\b")


def _safe_refusal(refusal: Refusal) -> dict[str, str]:
    """Do not expose SASE directory keys in preview text."""
    message = _PROJECT_KEY.sub("project", refusal.message)
    return {"code": refusal.code, "message": message}


def _preview_failure(fmt: str, out: TextIO, err: TextIO) -> int:
    """Keep Bob/SASE subprocess errors from echoing private task text."""
    if fmt == "json":
        _dump(
            {
                "schema_version": COMMANDS_SCHEMA_VERSION,
                "command": "preview",
                "ok": False,
                "error": {
                    "code": "preview_unavailable",
                    "message": "Could not read the requested task preview.",
                },
            },
            out,
        )
    else:
        err.write("error: could not read the requested task preview\n")
    return 1


# --------------------------------------------------------------------------- #
# mirror
# --------------------------------------------------------------------------- #


def _mirror_failure(fmt: str, out: TextIO, err: TextIO) -> int:
    """Keep Bob/SASE subprocess errors from echoing private task text."""
    if fmt == "json":
        _dump(
            {
                "schema_version": COMMANDS_SCHEMA_VERSION,
                "command": "mirror",
                "ok": False,
                "error": {
                    "code": "mirror_unavailable",
                    "message": "Could not read the requested task mirror.",
                },
            },
            out,
        )
    else:
        err.write("error: could not read the requested task mirror\n")
    return 1


def _read_only_stored_digest(
    request: AgentRequest, env: Mapping[str, str] | None, bob: run_home.HomeBob
) -> str | None:
    """Best-effort stored mirror digest; ``None`` when no ledger row exists."""
    from bob_sase.ledger import ledger_path, readonly_ledger

    try:
        with readonly_ledger(ledger_path(env)) as ledger:
            current = run_home.own_request(ledger, bob, request) if ledger else None
    except Exception:
        return None
    return current.mirror_digest if current is not None else None


def _mirror_linked_tasks(
    request: AgentRequest,
    *,
    bob: BobClient,
    projects: Sequence[SaseProject],
    resolver: VisibilityResolver,
    config: BobSaseConfig,
    destination: object,
    visibility: object,
    env: Mapping[str, str] | None,
) -> tuple[LinkedTasks, tuple[LinkedCopy, ...]]:
    """The linked tasks and copies of a fresh draft, read without any lock."""
    from bob_sase.intake import SaseDirectory
    from bob_sase.ledger import ledger_path, readonly_ledger

    project = next((item for item in projects if item.name == destination), None)
    with readonly_ledger(ledger_path(env)) as ledger:
        finder = LinkedTaskFinder(
            bob=bob,
            directory=SaseDirectory(lambda: projects, lambda: resolver),
            config=config,
            ledger=ledger,
        )
        audience = visibility if isinstance(visibility, str) else None
        linked = finder.find(
            request,
            project=project,
            visibility=audience,
            authors=finder.preview_authors(request),
            copies=request.mirror_capable,
        )
        return linked, linked.copies


def _mirror_instructions(
    request: AgentRequest, *, private_sources: frozenset[str], linked: LinkedTasks
) -> dict[str, Any]:
    """The bead's Instructions section exactly as drafted now, and its warnings."""
    text = (
        render_instructions(
            request,
            MirrorPolicy.bead,
            private_sources=private_sources,
            bound_beads=linked.bound_beads,
            public_reports=linked.public_reports,
        )
        if request.mirror_capable
        else None
    )
    warnings = [
        f"agent_instructions on {stem} cannot be read: {why}"
        for stem, why in unreadable_instructions(
            request, private_sources=private_sources
        )
    ]
    if text is not None and len(text) > INSTRUCTIONS_WARN_CHARS:
        warnings.append(
            f"{len(text):,} characters of instructions go to every agent on this task "
            f"· aim for {INSTRUCTIONS_WARN_CHARS:,} or fewer"
        )
    return {"text": text, "warnings": warnings}


def run_mirror(
    locator: str,
    *,
    fmt: str,
    config: BobSaseConfig,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    """Read-only task-mirror preview: render, planned attachments, parity, digest.

    Never anchors, never takes the ledger writer lock, and never writes the
    vault or the stores. Task text beyond the sanitized render never enters
    the result or errors, following the claim ``--dry-run`` privacy rules.
    """
    try:
        bob = BobClient(config.bob_bin, env=env)
        request = bob.request_for_task(locator)
        sase = SaseClient(env=env)
        projects, repos = sase.projects(), sase.repos()
    except (BobSaseError, ValueError):
        return _mirror_failure(fmt, out, err)

    resolver = VisibilityResolver(repos, env=env)
    retired = retired_tag_refusal(request)
    try:
        report = _preview_request(request, projects, resolver, config)
    except (BobSaseError, ValueError):
        return _mirror_failure(fmt, out, err)
    route = report.get("route")
    visibility = report.get("visibility")
    project_name = route.get("project") if isinstance(route, Mapping) else None
    block = report.get("sase_block")
    mode = None
    if isinstance(block, Mapping) and block.get("mode"):
        mode = block["mode"]
    if not mode:
        mode = dispatch_mode(request.mode or "direct")
    if retired is not None:
        mode = "refused"
    audience = visibility if visibility in ("public", "private") else "unknown"

    private_sources = frozenset(
        stem.casefold() for stem in config.private_sources or ()
    )
    linked, copies = _mirror_linked_tasks(
        request,
        bob=bob,
        projects=projects,
        resolver=resolver,
        config=config,
        destination=project_name,
        visibility=visibility,
        env=env,
    )
    bound = linked.bound_beads
    render = render_task_mirror(
        request,
        MirrorPolicy.bead,
        private_sources=private_sources,
        bound_beads=bound,
        linked_titles=linked.titles,
        public_reports=linked.public_reports,
        report_facts=linked.report_facts,
    )
    if render.attachments and not render.holds and retired is None:
        from bob_sase.draft import load_task_attachments, prepare_bead_projection
        from bob_sase.store import StoreError

        try:
            attachments = load_task_attachments(bob, request, render=render)
            projection = prepare_bead_projection(
                request,
                attachments,
                render=render,
                private_sources=private_sources,
                linked=linked,
            )
        except (BobSaseError, StoreError):
            return _mirror_failure(fmt, out, err)
        render = projection.worker
        digest = projection.digest()
    else:
        digest = mirror_digest(render)
    stored = _read_only_stored_digest(request, env, bob)
    instructions = _mirror_instructions(
        request, private_sources=private_sources, linked=linked
    )
    shown = linked if request.mirror_capable else LinkedTasks()
    section = render_linked_tasks(shown, {copy.locator: copy.name for copy in copies})

    planned = (
        []
        if retired is not None
        else [
            {
                "label": item.label,
                "kind": item.source.kind,
                "size_bytes": item.source.size_bytes,
                "audience": audience,
            }
            for item in render.attachments
        ]
    )
    holds = [
        {"code": code, "message": HOLD_MESSAGES.get(code, code)}
        for code in render.holds
    ]
    if retired is not None:
        holds.append({"code": retired.code, "message": retired.message})
    parity: dict[str, dict[str, str]] = {
        "rows": dict(render.parity.rows),
        "attachments": {
            str(key): value for key, value in render.parity.attachments.items()
        },
    }
    payload: dict[str, Any] = {
        "schema_version": COMMANDS_SCHEMA_VERSION,
        "command": "mirror",
        "ok": True,
        "route": (
            {"project": project_name, "via": route.get("via")}
            if isinstance(route, Mapping)
            else None
        ),
        "visibility": visibility,
        "mode": mode,
        "render": render.text,
        "parts": [part.to_json() for part in render.parts],
        "agent_instructions": instructions,
        "linked_tasks": {
            "text": section.text,
            "private": section.private,
            "unreadable": section.unreadable,
            "over_limit": section.over_limit,
            "files": [
                {
                    "name": copy.name,
                    "size_bytes": copy.size,
                    "audience": audience,
                    "text": copy.data.decode(),
                }
                for copy in copies
            ],
        },
        "attachments": planned,
        "holds": holds,
        "parity": parity,
        "mirror_digest": digest,
        "stored_mirror_digest": stored,
    }
    if fmt == "json":
        _dump(payload, out)
        return 0
    glyph = _VISIBILITY_GLYPHS.get(visibility or "", "?")
    dest = f" → {project_name} {glyph}".rstrip() if project_name else " (no route)"
    out.write(f"Mirror{dest} · mode {mode} · {visibility or 'unknown'}\n")
    out.write(f"  mirror_digest  {digest}\n")
    out.write(f"  stored_digest  {stored or 'none'}\n")
    if render.text:
        out.write("\nBead render:\n")
        out.write(render.text + "\n")
    else:
        out.write("\nBead render: (withheld)\n")
    if instructions["text"] is not None:
        out.write(f"\nInstructions:\n{instructions['text']}\n")
    else:
        out.write("\nInstructions: none\n")
    for warning in instructions["warnings"]:
        out.write(f"⚠ {warning}\n")
    if section.text is not None:
        out.write(f"\nLinked Tasks:\n{section.text}\n")
    else:
        out.write("\nLinked Tasks: none\n")
    if copies:
        out.write("\nLinked Task Files:\n")
        for copy in copies:
            out.write(f"  {copy.name} · {copy.size} bytes · {audience}\n")
            out.write(copy.data.decode())
    if planned:
        out.write("\nAttachments:\n")
        for entry in planned:
            size = entry["size_bytes"]
            size_text = f"{size} bytes" if size is not None else "size unknown"
            out.write(
                f"  {entry['label']} · {entry['kind']} · "
                f"{size_text} · {entry['audience']}\n"
            )
    else:
        out.write("\nAttachments: none\n")
    if holds:
        out.write("\nHolds:\n")
        for hold in holds:
            out.write(f"  {hold['code']}: {hold['message']}\n")
    else:
        out.write("\nHolds: none\n")
    out.write("\nParity:\n")
    row_states: dict[str, str] = parity["rows"]
    if row_states:
        rendered = sum(1 for state in row_states.values() if state == "rendered")
        out.write(f"  rows: {len(row_states)} tracked · {rendered} rendered\n")
        for row_id, state in row_states.items():
            out.write(f"    {row_id}: {state}\n")
    else:
        out.write("  rows: none tracked\n")
    attachment_states: dict[str, str] = parity["attachments"]
    if attachment_states:
        out.write(f"  attachments: {len(attachment_states)} tracked\n")
        for key, state in attachment_states.items():
            out.write(f"    {key}: {state}\n")
    else:
        out.write("  attachments: none tracked\n")
    out.write("\nManaged and generated rows stay out by rule and never enter parity.\n")
    return 0


# --------------------------------------------------------------------------- #
# life-area sentinel check
# --------------------------------------------------------------------------- #


def run_area_check(
    areas: Sequence[str],
    *,
    fmt: str,
    config: BobSaseConfig,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    """Freshly prove output-store privacy and synthetic routing per area."""
    try:
        sase = SaseClient(env=env)
        projects, repos = sase.projects(), sase.repos()
    except BobSaseError:
        if fmt == "json":
            _dump({"schema_version": 1, "ok": False, "areas": {}}, out)
        else:
            err.write("error: could not read the enabled SASE projects and repos\n")
        return 1

    resolver = VisibilityResolver(repos, env=env)
    results: dict[str, dict[str, Any]] = {}
    for index, area in enumerate(areas, start=1):
        output_key = f"Area {index}"
        matches = [project for project in projects if project.answers_to(area)]
        if len(matches) != 1:
            results[output_key] = {
                "ok": False,
                "project": None,
                "stores": {},
                "attachments": {"present": False, "ok": False},
                "sentinels_clean": False,
                "reason": "area is missing or ambiguous",
            }
            continue

        project = matches[0]
        output_key = project.name
        if output_key in results:
            output_key = f"{project.name} ({index})"
        stores: dict[str, dict[str, Any]] = {}
        for store_name in ("primary", "beads", "plans", "research", "agents"):
            visibility = resolver.for_store(project, store_name, fresh=True)
            stores[store_name] = {
                "visibility": visibility.visibility,
                "source": visibility.source,
                "ok": visibility.visibility == "private",
            }

        attachments = [
            repo
            for repo in repos
            if repo.project_key == project.key
            and repo.kind == "sidecar"
            and repo.name == "attachments"
        ]
        if attachments:
            attachment_vis = resolver.for_store(project, "attachments", fresh=True)
            attachment_result = {
                "present": True,
                "visibility": attachment_vis.visibility,
                "ok": attachment_vis.visibility == "private",
            }
        else:
            attachment_result = {"present": False, "ok": True}

        sentinels_clean = _synthetic_sentinel_check(project, projects, resolver, config)
        results[output_key] = {
            "ok": (
                all(item["ok"] for item in stores.values())
                and attachment_result["ok"]
                and sentinels_clean
            ),
            "project": project.name,
            "stores": stores,
            "attachments": attachment_result,
            "sentinels_clean": sentinels_clean,
        }

    report = {
        "schema_version": 1,
        "ok": all(item["ok"] for item in results.values()),
        "areas": results,
    }
    if fmt == "json":
        _dump(report, out)
    else:
        for area, result in results.items():
            label = result["project"] or area
            out.write(f"{'✓' if result['ok'] else '✗'} {label}\n")
        out.write(
            f"{sum(bool(item['ok']) for item in results.values())}/"
            f"{len(results)} areas passed\n"
        )
    return 0 if report["ok"] else 1


def _synthetic_sentinel_check(
    project: Any,
    projects: Sequence[Any],
    resolver: VisibilityResolver,
    config: BobSaseConfig,
) -> bool:
    """Exercise the normal checks and audit all disposable emitted surfaces."""
    sentinel = _AREA_SENTINEL
    public_fallback = next(
        (candidate for candidate in projects if candidate.key != project.key), None
    )
    if public_fallback is None:
        from bob_sase.sase_client import SaseProject

        public_fallback = SaseProject(
            key="synthetic-public-fallback",
            name="Synthetic public fallback",
            aliases=(),
        )
    fixture: dict[str, Any] = {
        "locator": "synthetic.md#^private-sentinel",
        "block_id": "private-sentinel",
        "digest": "0" * 12,
        "lane": "ready",
        "line": 1,
        "eligible": True,
        "mode": None,
        "residence": "synthetic.md",
        "parent_chain": [
            {
                "stem": "synthetic-private-source",
                "kind": "project",
                "project_name_aliases": [],
                "sase_project": None,
            },
            {
                "stem": project.name,
                "kind": "project",
                "project_name_aliases": [],
                "sase_project": None,
            },
            {
                "stem": public_fallback.name,
                "kind": "project",
                "project_name_aliases": [],
                "sase_project": None,
            },
        ],
        "snapshot": {
            "title": sentinel,
            "reqs": [{"text": sentinel}],
            "notes": [],
            "images": [],
        },
        "flags": {},
        "agent_links": [],
        "sase_block": {
            "state": "absent",
            "text": None,
            "line": None,
            "revision": None,
            "diagnostics": [],
        },
    }
    with tempfile.TemporaryDirectory(prefix="sase-bob-area-check-") as directory:
        fixture_path = Path(directory) / "request.json"
        fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
        request = AgentRequest.from_json(json.loads(fixture_path.read_text()))

        def visibility(destination: Any, mode: str) -> StoreVisibility:
            if destination.key == project.key:
                return resolver.for_project_mode(destination, mode)
            if destination.key == public_fallback.key:
                return StoreVisibility("synthetic-public", "public", "metadata")
            return StoreVisibility(None, "unknown", "none", "synthetic route")

        synthetic_config = BobSaseConfig(
            allow_public=True,
            private_sources=("synthetic-private-source",),
            enforcement=type(config.enforcement)(enabled=True),
            modes=type(config.modes)(plan=True, research=True),
        )
        from bob_sase.enforcement import (
            EnforcementSupport,
            ModeCapabilities,
            PlanSupport,
            ResearchSupport,
        )
        from bob_sase.sase_api import SaseNotifier

        capabilities = ModeCapabilities(
            enforcement=EnforcementSupport(True, True),
            plan=PlanSupport(True),
            research=ResearchSupport(True, True),
            research_swarm_macro=True,
        )
        captured_stdout = StringIO()
        captured_stderr = StringIO()
        captured_logs: list[str] = []
        notification_attempts: list[str] = []

        def capture_notification(
            _notifier: Any,
            *,
            key: str,
            title: str,
            notes: Sequence[str],
            icon: str = "⚠",
        ) -> None:
            notification_attempts.append(
                json.dumps(
                    {"key": key, "title": title, "notes": list(notes), "icon": icon},
                    sort_keys=True,
                )
            )

        class _AuditHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured_logs.append(self.format(record))

        audit_handler = _AuditHandler()
        root_logger = logging.getLogger()
        root_logger.addHandler(audit_handler)
        notification_patch = patch.object(SaseNotifier, "notify", capture_notification)
        notification_patch.start()
        private_ok: dict[str, bool] = {}
        public_refused: dict[str, bool] = {}
        captured_outputs: list[str] = []
        try:
            with redirect_stdout(captured_stdout), redirect_stderr(captured_stderr):
                for mode in _PREVIEW_MODES:
                    routed = route_request(request, (project, public_fallback), {})
                    if not isinstance(routed, Route):
                        private_ok[mode] = False
                        captured_outputs.append(
                            json.dumps({"route_refusal": routed.to_json()})
                        )
                        continue
                    store = visibility(routed.project, mode)
                    refusals = task_refusals(
                        request,
                        synthetic_config,
                        mode=mode,
                        capabilities=capabilities,
                    )
                    refusals.extend(
                        qualify_exposure(
                            request, routed, store, synthetic_config, mode=mode
                        )
                    )
                    private_ok[mode] = (
                        routed.project.key == project.key
                        and store.visibility == "private"
                        and not refusals
                    )
                    captured_outputs.append(
                        json.dumps(
                            {
                                "route": routed.to_json(),
                                "store": store.to_json(),
                                "refusals": [item.to_json() for item in refusals],
                            },
                            sort_keys=True,
                        )
                    )

                    # Put a public destination before the private area in the
                    # private source's chain. It must refuse there without
                    # searching farther down the chain for a private fallback.
                    public_fixture = dict(fixture)
                    public_fixture["locator"] = "synthetic.md#^public-refusal"
                    public_fixture["block_id"] = "public-refusal"
                    public_fixture["parent_chain"] = [
                        fixture["parent_chain"][0],
                        {
                            "stem": public_fallback.name,
                            "kind": "project",
                            "project_name_aliases": [],
                            "sase_project": None,
                        },
                        fixture["parent_chain"][1],
                    ]
                    public_request = AgentRequest.from_json(public_fixture)
                    public_route = route_request(
                        public_request, (project, public_fallback), {}
                    )
                    if isinstance(public_route, Route):
                        public_store = visibility(public_route.project, mode)
                        public_refusals = task_refusals(
                            public_request,
                            synthetic_config,
                            mode=mode,
                            capabilities=capabilities,
                        )
                        public_refusals.extend(
                            qualify_exposure(
                                public_request,
                                public_route,
                                public_store,
                                synthetic_config,
                                mode=mode,
                            )
                        )
                        public_refused[mode] = (
                            public_route.project.key == public_fallback.key
                            and any(
                                item.code == "private_source"
                                for item in public_refusals
                            )
                        )
                        captured_outputs.append(
                            json.dumps(
                                {
                                    "route": public_route.to_json(),
                                    "store": public_store.to_json(),
                                    "refusals": [
                                        item.to_json() for item in public_refusals
                                    ],
                                },
                                sort_keys=True,
                            )
                        )
                    else:
                        public_refused[mode] = False
                        captured_outputs.append(
                            json.dumps({"route_refusal": public_route.to_json()})
                        )
        except Exception:
            return False
        finally:
            notification_patch.stop()
            root_logger.removeHandler(audit_handler)

        audit_surfaces = [
            *captured_outputs,
            captured_stdout.getvalue(),
            captured_stderr.getvalue(),
            *captured_logs,
            *notification_attempts,
        ]
        clean = not any(sentinel in surface for surface in audit_surfaces)
        return (
            all(private_ok.values())
            and all(public_refused.values())
            and clean
            and not notification_attempts
        )


# --------------------------------------------------------------------------- #
# dispatch
# --------------------------------------------------------------------------- #


def run_dispatch_status(
    *,
    fmt: str,
    config: BobSaseConfig,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    from bob_sase.harvest import dispatch_status

    try:
        status = dispatch_status(config, env=env)
    except BobSaseError as exc:
        return _fail("dispatch.status", exc, fmt, out, err)
    if fmt == "json":
        _dump(status.to_json(), out)
    else:
        _print_dispatch_status(status, out)
    return 0


def run_dispatch_handoff(
    action: str,
    *,
    out: TextIO,
    env: Mapping[str, str] | None = None,
    admission: Admission | None = None,
) -> int:
    """Run the authority handoff; outcomes are always one JSON line and exit 0."""
    import json

    from bob_sase.handoff import dispatch_handoff

    out.write(
        json.dumps(
            dispatch_handoff(action, env=env, admission=admission), sort_keys=True
        )
        + "\n"
    )
    return 0


def run_dispatch_pause(
    *,
    fmt: str,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    try:
        reason = pause_dispatch(env)
    except BobSaseError as exc:
        return _fail("dispatch.pause", exc, fmt, out, err)
    if fmt == "json":
        _dump(
            {
                "schema_version": COMMANDS_SCHEMA_VERSION,
                "command": "dispatch.pause",
                "ok": True,
                "trip": reason,
            },
            out,
        )
    else:
        out.write(
            f"Dispatch paused (intake tripped: {reason}). Harvest keeps running.\n"
        )
    return 0


def run_dispatch_resume(
    reason: str,
    *,
    fmt: str,
    out: TextIO,
    err: TextIO,
    env: Mapping[str, str] | None = None,
) -> int:
    try:
        cleared = resume_dispatch(reason, env=env)
    except ValueError as exc:
        err.write(f"error: {exc}\n")
        return 2
    except BobSaseError as exc:
        return _fail("dispatch.resume", exc, fmt, out, err)
    if fmt == "json":
        _dump(
            {
                "schema_version": COMMANDS_SCHEMA_VERSION,
                "command": "dispatch.resume",
                "ok": True,
                "cleared": cleared,
            },
            out,
        )
    elif cleared:
        out.write(f"Dispatch resumed (cleared: {cleared}).\n")
    else:
        out.write("Dispatch was not tripped.\n")
    return 0


def _print_dispatch_status(status: DispatchStatus, out: TextIO) -> None:
    trip = (
        "none"
        if status.trip_reason is None
        else f"{status.trip_reason} at {status.trip_at}"
    )
    counts = (
        " · ".join(f"{state} {n}" for state, n in sorted(status.counts.items()))
        or "none"
    )
    out.write(f"Dispatch intake {status.intake}\n")
    out.write(f"  trip    {trip}\n")
    out.write(
        f"  today   {status.budget_used} "
        f"{'request' if status.budget_used == 1 else 'requests'} "
        f"({status.budget_day})\n"
    )
    out.write(f"  counts  {counts}\n")
    if status.waits:
        out.write(f"  waits   {_waits_line(status)}\n")
    if status.picking:
        out.write(f"  picks   {status.picking} · {MACHINE_TO_PICK}\n")
    out.write(f"  starts  {_start_times_line(status.start_times)}\n")
    out.write(f"  last    {_last_run_line(status.last_tick)}\n")
    if status.rest:
        times = status.rest.to_json()
        out.write(f"  rest    since {times['since']} · looked {times['looked_at']}\n")
    if status.last_lane:
        out.write(f"  lane    {_last_run_line(status.last_lane)}\n")


def _waits_line(status: DispatchStatus) -> str:
    """How many tags wait. The scan says which, and for what.

    A logged run that has to stop first is named here, too: its machine can be off.
    """
    line = str(sum(status.waits.values()))
    if status.waits.get("needs_you"):
        line += f" · {status.waits['needs_you']} needs you"
    for agent, machine in status.stopping:
        line += f" · {stopping_text(agent, machine)}"
    return f"{line} · `sase bob scan --dry-run` lists them"


def _last_run_line(last: Mapping[str, object] | None) -> str:
    if not last:
        return "none"
    return (
        f"outcome={last.get('outcome')} intake={last.get('intake')}"
        f" reason={last.get('reason') or '-'}"
    )


def _start_times_line(times: StartTimes) -> str:
    if times.median is None or times.slowest_tenth is None:
        return "none from a tag in 7 days"
    return (
        f"{times.starts} from a tag in 7 days: half within {times.median:.0f}s of it, "
        f"slowest tenth over {times.slowest_tenth:.0f}s"
    )


# --------------------------------------------------------------------------- #
# Plumbing
# --------------------------------------------------------------------------- #


def exit_code(exc: BobSaseError) -> int:
    """``2`` for refusals, ``1`` for problems on this host."""
    if isinstance(exc, AgentNotFoundError | BeadTaskRefused):
        return 2
    # A refusal from bob carries its JSON error code; clap's usage errors
    # (an old bob without `bob agents`) also exit 2 but are a host problem.
    if (
        isinstance(exc, BobCommandError)
        and exc.error_code is not None
        and exc.returncode in (2, 3)
    ):
        return 2
    return 1


def _fail(
    command: str,
    exc: BobSaseError,
    fmt: str,
    out: TextIO,
    err: TextIO,
    *,
    code: int | None = None,
) -> int:
    code = exit_code(exc) if code is None else code
    if fmt == "json":
        error: dict[str, Any] = {"message": exc.message, "hint": exc.hint}
        if isinstance(exc, BobCommandError):
            error["code"] = exc.error_code
        elif isinstance(exc, AgentNotFoundError):
            error["code"] = "agent_not_found"
        elif isinstance(exc, BeadTaskRefused):
            error["code"] = exc.code
        elif isinstance(exc, ReturnNotRecorded):
            error["code"] = "return_failed"
        _dump(
            {
                "schema_version": COMMANDS_SCHEMA_VERSION,
                "command": command,
                "ok": False,
                "error": error,
            },
            out,
        )
    else:
        err.write(f"error: {exc.message}\n")
        if exc.hint:
            err.write(f"hint: {exc.hint}\n")
    return code


def _dump(payload: Mapping[str, Any], out: TextIO) -> None:
    json.dump(payload, out, indent=2, sort_keys=True, ensure_ascii=False)
    out.write("\n")


def display_width(text: str) -> int:
    """Terminal cells ``text`` takes (wide glyphs such as 🔒 take two)."""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def _truncate(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


__all__ = [
    "COMMANDS_SCHEMA_VERSION",
    "claim_exit_code",
    "display_width",
    "exit_code",
    "run_answer",
    "run_bind",
    "run_claim",
    "run_dispatch_pause",
    "run_dispatch_resume",
    "run_dispatch_status",
    "run_mail",
    "run_mirror",
    "run_refresh",
    "run_scan",
]
