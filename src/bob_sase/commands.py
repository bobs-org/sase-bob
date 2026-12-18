"""Run and print ``sase bob`` bridge and dispatch commands.

:mod:`bob_sase.cli` stays cheap to import and hands these commands here.
Commands print text by default or one JSON object with ``-f json``
(``schema_version: 1``; see ``docs/commands.md``), except dispatch handoff,
which always prints its counts-only JSON contract. A failure prints
``error:``/``hint:`` lines on stderr, or a JSON ``ok: false`` envelope with
``-f json``.

Exit codes: ``0`` done; ``1`` a problem on this host (bob or sase missing,
a timeout, an unreadable answer, or a per-agent refresh error); ``2`` a
refusal (no such agent, or bob refused the bind).
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any, Final, TextIO

from bob_sase.bob_client import BobClient
from bob_sase.bridge import (
    AgentNotFoundError,
    BindReport,
    RefreshReport,
    bind_agent,
    refresh,
)
from bob_sase.config import BobSaseConfig
from bob_sase.errors import BobCommandError, BobSaseError
from bob_sase.harvest import DispatchStatus, pause_dispatch, resume_dispatch
from bob_sase.sase_api import Admission
from bob_sase.sase_client import SaseClient
from bob_sase.scan import ScanItem, ScanReport, scan
from bob_sase.visibility import VisibilityResolver

COMMANDS_SCHEMA_VERSION: Final = 1
TITLE_WIDTH: Final = 44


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
        report = bind_agent(locator, agent, bob=bob, sase=sase, run=run)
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
        report = refresh(names, bob=bob, sase=sase, env=env)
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
        visibility=resolver.for_project_mode,
        warnings=(*config.issues, *requests.warnings),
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
    if not item.refusals:
        return "✓ would launch"
    first = item.refusals[0].message
    more = len(item.refusals) - 1
    return f"{first} (+{more} more)" if more else first


def _print_scan(report: ScanReport, out: TextIO) -> None:
    header = ("ROUTE", "MODE", "SIZE", "TASK", "REFUSAL")
    rows = [
        (
            _route_cell(item),
            item.request.mode or "—",
            item.size,
            _truncate(item.request.snapshot.title, TITLE_WIDTH),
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
    refused = tagged - report.launchable
    out.write(
        f"\n{tagged} tagged · {report.launchable} would launch · {refused} refused "
        "· dry run: nothing was written or launched\n"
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
    last = status.last_tick
    if last:
        last_line = (
            f"outcome={last.get('outcome')} intake={last.get('intake')}"
            f" reason={last.get('reason') or '-'}"
        )
    else:
        last_line = "none"
    out.write(f"Dispatch intake {status.intake}\n")
    out.write(f"  trip    {trip}\n")
    out.write(
        f"  budget  {status.budget_used} used · {status.budget_left} left · "
        f"cap {status.budget_cap} ({status.budget_day})\n"
    )
    out.write(f"  counts  {counts}\n")
    out.write(f"  last    {last_line}\n")


# --------------------------------------------------------------------------- #
# Plumbing
# --------------------------------------------------------------------------- #


def exit_code(exc: BobSaseError) -> int:
    """``2`` for refusals, ``1`` for problems on this host."""
    if isinstance(exc, AgentNotFoundError):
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


def _fail(command: str, exc: BobSaseError, fmt: str, out: TextIO, err: TextIO) -> int:
    code = exit_code(exc)
    if fmt == "json":
        error: dict[str, Any] = {"message": exc.message, "hint": exc.hint}
        if isinstance(exc, BobCommandError):
            error["code"] = exc.error_code
        elif isinstance(exc, AgentNotFoundError):
            error["code"] = "agent_not_found"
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
    "display_width",
    "exit_code",
    "run_bind",
    "run_dispatch_pause",
    "run_dispatch_resume",
    "run_dispatch_status",
    "run_refresh",
    "run_scan",
]
