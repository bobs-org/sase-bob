"""The ``#bob`` macro journal: a small local log of what each macro step did.

The macro's steps must never block or fail a launch, so they swallow every
problem. This journal is where those problems go instead. It lives in this
host's SASE state dir (``$SASE_HOME/bob_sase/``, else ``~/.sase/bob_sase/``),
never in the vault, and ``sase bob status`` and ``sase bob doctor`` surface
its recent problems.

Writes are best-effort: a journal that cannot be written is ignored, because
the journal exists to keep the launch path quiet.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

JOURNAL_SCHEMA_VERSION: Final = 1
JOURNAL_FILE: Final = "macro_journal.jsonl"
#: Trim the journal once it grows past this many bytes...
MAX_BYTES: Final = 256 * 1024
#: ...keeping this many of the newest entries.
KEEP_ENTRIES: Final = 400
#: ``status`` and ``doctor`` report problems from this window.
PROBLEM_WINDOW: Final = timedelta(days=7)

Level = Literal["ok", "info", "warn", "error"]
LEVELS: Final[frozenset[str]] = frozenset({"ok", "info", "warn", "error"})
PROBLEM_LEVELS: Final[frozenset[str]] = frozenset({"warn", "error"})


def state_dir(env: Mapping[str, str] | None = None) -> Path:
    """sase-bob's state dir on this host (never inside the vault)."""
    source = os.environ if env is None else env
    home = source.get("SASE_HOME", "").strip()
    root = Path(home).expanduser() if home else Path.home() / ".sase"
    return root / "bob_sase"


def journal_path(env: Mapping[str, str] | None = None) -> Path:
    return state_dir(env) / JOURNAL_FILE


@dataclass(frozen=True)
class JournalEntry:
    """One macro step outcome."""

    step: str
    level: Level
    message: str
    agent: str | None = None
    run: str | None = None
    locator: str | None = None
    code: str | None = None
    hint: str | None = None
    at: str = ""

    @property
    def is_problem(self) -> bool:
        return self.level in PROBLEM_LEVELS

    @property
    def when(self) -> datetime | None:
        try:
            stamp = datetime.fromisoformat(self.at)
        except ValueError:
            return None
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": JOURNAL_SCHEMA_VERSION,
            "at": self.at,
            "step": self.step,
            "level": self.level,
            "message": self.message,
            "agent": self.agent,
            "run": self.run,
            "locator": self.locator,
            "code": self.code,
            "hint": self.hint,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> JournalEntry | None:
        level = data.get("level")
        step = data.get("step")
        message = data.get("message")
        if level not in LEVELS or not isinstance(step, str):
            return None
        if not isinstance(message, str):
            return None

        def text(key: str) -> str | None:
            value = data.get(key)
            return value if isinstance(value, str) and value else None

        return cls(
            step=step,
            level=level,
            message=message,
            agent=text("agent"),
            run=text("run"),
            locator=text("locator"),
            code=text("code"),
            hint=text("hint"),
            at=text("at") or "",
        )


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def append(entry: JournalEntry, env: Mapping[str, str] | None = None) -> bool:
    """Append one entry; returns False (never raises) when the write fails."""
    if not entry.at:
        entry = replace(entry, at=now_iso())
    path = journal_path(env)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry.to_json(), ensure_ascii=False) + "\n")
        if path.stat().st_size > MAX_BYTES:
            _trim(path)
    except OSError:
        return False
    return True


def read(env: Mapping[str, str] | None = None) -> list[JournalEntry]:
    """Every readable entry, oldest first; unreadable lines are skipped."""
    path = journal_path(env)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    entries: list[JournalEntry] = []
    for line in lines:
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, Mapping):
            entry = JournalEntry.from_json(data)
            if entry is not None:
                entries.append(entry)
    return entries


def recent_problems(
    entries: Iterable[JournalEntry],
    *,
    now: datetime | None = None,
    window: timedelta = PROBLEM_WINDOW,
) -> list[JournalEntry]:
    """Problem entries (``warn``/``error``) inside ``window``, oldest first."""
    cutoff = (now or datetime.now(UTC)) - window
    problems: list[JournalEntry] = []
    for entry in entries:
        when = entry.when
        if entry.is_problem and when is not None and when >= cutoff:
            problems.append(entry)
    return problems


def describe(entry: JournalEntry) -> str:
    """One line for ``status``/``doctor``: who, which step, and what happened."""
    who = entry.agent or "an unnamed agent"
    where = f" on {entry.locator}" if entry.locator else ""
    return f"{entry.step} for {who}{where}: {entry.message}"


def _trim(path: Path) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()[-KEEP_ENTRIES:]
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    tmp.replace(path)


__all__ = [
    "JOURNAL_FILE",
    "JOURNAL_SCHEMA_VERSION",
    "PROBLEM_WINDOW",
    "JournalEntry",
    "Level",
    "append",
    "describe",
    "journal_path",
    "read",
    "recent_problems",
    "state_dir",
]
