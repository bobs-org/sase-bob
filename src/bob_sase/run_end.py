"""Harvest a finished SASE run's end from its artifacts dir.

SASE writes ``done.json`` into a run's artifacts dir when the run ends:

- ``outcome``: ``completed``, or ``failed`` (also ``epic_launch_failed``,
  ``timeout``, ``lost``, ``killed``), among others;
- ``finished_at``: the end, as epoch seconds;
- ``error``: a one-line failure summary, on failures;
- ``step_output._raw``: the agent's final response;
- ``response_path``: the chat transcript (``## Prompt`` … ``## Response``);
- ``step_output.meta_commits``: the commits the run made.

``sase bob bind`` (for an agent that already finished) and ``sase bob refresh``
turn that into the same agent-note update the ``#bob`` macro's post-steps
make: the response's ``bob-return`` block settles the state
(:mod:`bob_sase.returns`), a failed run is ``failed``, and a run with no
``done.json`` has no recorded end. Reading never raises.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from bob_sase.returns import ReturnBlock, read_return, response_tail, settle

DONE_FILE: Final = "done.json"
#: ``done.json`` outcomes that mean the run failed.
FAILED_OUTCOMES: Final = frozenset(
    {"failed", "epic_launch_failed", "timeout", "lost", "killed"}
)
#: The event a failed run's agent note gets (matches the macro's).
FAILED_EVENT: Final = "run ended without a return"

_RESPONSE_HEADING = re.compile(r"^## Response[ \t]*$", re.MULTILINE)


@dataclass(frozen=True)
class RunEnd:
    """What one finished run's artifacts say about its end."""

    outcome: str
    finished_at: str | None
    error: str | None
    response: str | None
    commits: int

    @property
    def failed(self) -> bool:
        return self.outcome in FAILED_OUTCOMES


@dataclass(frozen=True)
class EndUpdate:
    """The ``bob agents update`` one run end maps to."""

    state: str
    block: ReturnBlock | None
    event: str

    def update_kwargs(self) -> dict[str, Any]:
        block = self.block
        return {
            "state": self.state,
            "outcome": block.outcome if block else None,
            "summary": block.summary if block else None,
            "verify": block.verify if block else None,
            "evidence": block.evidence_payload() if block else None,
            "event": self.event,
        }


def read_run_end(artifacts_dir: Path | None) -> RunEnd | None:
    """The run's end, or ``None`` when it has no readable ``done.json``."""
    if artifacts_dir is None:
        return None
    done = _read_json(artifacts_dir / DONE_FILE)
    if done is None:
        return None
    step_output = done.get("step_output")
    output = step_output if isinstance(step_output, Mapping) else {}
    commits = output.get("meta_commits")
    return RunEnd(
        outcome=_text(done.get("outcome")) or "completed",
        finished_at=_instant(done.get("finished_at")),
        error=_one_line(done.get("error")),
        response=_response(output, done),
        commits=len(commits) if isinstance(commits, list) else 0,
    )


def end_update(end: RunEnd, *, status: str | None = None) -> EndUpdate:
    """Map a run's end to the agent-note update the macro's post-steps make."""
    facts = _end_facts(end, status)
    if end.failed:
        reason = f"{FAILED_EVENT}: {end.error}" if end.error else FAILED_EVENT
        return EndUpdate("failed", None, f"{reason} ({facts})")
    settlement = settle(read_return(response_tail(end.response or "")))
    event = f"{settlement.event}; {facts}" if settlement.event else facts
    return EndUpdate(settlement.state, settlement.block, event)


def _end_facts(end: RunEnd, status: str | None) -> str:
    parts = [f"run ended {end.finished_at}" if end.finished_at else "run ended"]
    if status:
        parts.append(f"sase {status}")
    if end.commits:
        parts.append(f"{end.commits} commit{'s' if end.commits != 1 else ''}")
    return " · ".join(parts)


def _response(output: Mapping[str, Any], done: Mapping[str, Any]) -> str | None:
    raw = output.get("_raw")
    if isinstance(raw, str) and raw.strip():
        return raw
    path = _text(done.get("response_path"))
    if path is None:
        return None
    try:
        transcript = Path(path).expanduser().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    # Only the response: the prompt holds the return-block example.
    headings = list(_RESPONSE_HEADING.finditer(transcript))
    if not headings:
        return None
    return transcript[headings[-1].end() :].strip() or None


def _read_json(path: Path) -> Mapping[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, Mapping) else None


def _instant(value: object) -> str | None:
    """Epoch seconds as a local ``YYYY-MM-DD HH:MM`` (stable across replays)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        stamp = datetime.fromtimestamp(float(value), UTC).astimezone()
    except (OverflowError, OSError, ValueError):
        return None
    return stamp.strftime("%Y-%m-%d %H:%M %Z").strip()


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _one_line(value: object) -> str | None:
    text = _text(value)
    if text is None:
        return None
    line = " ".join(text.split())
    return line if len(line) <= 160 else line[:159].rstrip() + "…"


__all__ = [
    "DONE_FILE",
    "FAILED_EVENT",
    "FAILED_OUTCOMES",
    "EndUpdate",
    "RunEnd",
    "end_update",
    "read_run_end",
]
