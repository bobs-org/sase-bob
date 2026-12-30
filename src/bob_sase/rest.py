"""Rest: let a tick with nothing to do stop after one cheap look.

A full tick opens bead stores and reads SASE's agent index, which takes seconds. On an
idle machine it finds nothing, minute after minute. So a full tick that found nothing to
do, with nothing under way, leaves a **rest mark** in the ledger: digests of what it
depended on. The next tick takes a **look** (:meth:`RestDesk.look`) under the same
locks. If nothing of that has changed, it stops there. Otherwise the same run goes on in
full.

**Who may leave a mark** (:meth:`RestDesk.settle`). Nothing may be left that a later
tick could finish without a change that the look sees: no tag, no cancel, no text, no
agent at work, no gate, and no stage that ran out of time or got no answer. The stages
say so through :meth:`~bob_sase.sase_api.RunReads.keep_awake`. An agent that is dead
without a verdict keeps nobody awake, and neither does a Failed card: another agent that
takes one over shows up in SASE's index.

**What the look compares.** The vault's notes, the edits that bob has queued, the agent
notes that this machine follows, the admission journal, SASE's agent index, the ledger,
and the configuration. It is taken before the stages, so a change while they run differs
the next time. It reads file metadata and asks bob for the rest.

Other machines write their agent notes into the vault all the time. If only such notes
changed, bob is asked for the tagged tasks once: a task can stand in one of them.

**When a rest ends.** At the first change, when the hourly check for late links falls
due, after ``dispatch.rest_seconds``, and before SASE would call the last admission
report too old. When a look fails, the tick runs in full.

A mark holds digests and times, never vault text or a path.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol

from bob_sase.cancel import CANCELING
from bob_sase.config import BobSaseConfig
from bob_sase.harvest import LAST_LANE_KEY
from bob_sase.intake import READ_AT_KEY
from bob_sase.late_links import CHECK_EVERY, load_late_check
from bob_sase.launch import host_slug
from bob_sase.ledger import (
    LAUNCH_AUTHORITY_KEY,
    LAUNCH_ROLLBACK_KEY,
    Ledger,
    LedgerState,
    Request,
)
from bob_sase.ledger.rows import iso, when
from bob_sase.live_reach import ReachDesk
from bob_sase.models import (
    UNREVIEWED_STATES,
    AgentList,
    AgentNote,
    RequestsReport,
    owner_of,
)
from bob_sase.paths import vault_dir
from bob_sase.sase_api import STORES_FAILED, Admission, RunReads

S = LedgerState

#: Ledger ``meta``: the rest mark. There is none while the machine is busy.
REST_KEY: Final = "rest"
#: What a resting tick gives as its reason, and the time of the look in ``stage_ms``.
REST_REASON: Final = "rest"
LOOK_STEP: Final = "look"
#: When the next tick comes, at the latest.
NEXT_TICK: Final = timedelta(seconds=60)
#: The counts that say nothing about work: tags that nobody has to take, and the report.
_STILL: Final = frozenset({"tagged", "foreign", "reported"})
#: What bob reads for tasks besides the notes, as folder and suffix under the vault.
_QUEUES: Final = (
    (".bob/note-queue", ".jsonl"),
    ("_conflicts/journal", ".jsonl"),
)
_TASK_SETTINGS: Final = ".obsidian/plugins/obsidian-tasks-plugin/data.json"

#: One file as the look knows it: path, mtime, ctime, size, and inode.
_File = tuple[str, int, int, int, int]


class RestBob(Protocol):
    """The two lists that the look asks bob for."""

    def list_agents(self) -> AgentList: ...

    def requests(self) -> RequestsReport: ...


class _NoAnswerError(Exception):
    """The look cannot tell whether anything changed."""


@dataclass(frozen=True)
class Seen:
    """What one look saw, each part as a digest."""

    #: Every note but the listed agent notes, the queued edits, and the task settings.
    vault: str
    #: The files of the listed agent notes.
    agent_files: str
    #: What those notes say, for the ones that this machine follows.
    cards: str
    admission: str
    index: str
    config: str


@dataclass(frozen=True)
class RestMark:
    """A machine at rest."""

    #: When the look of the last full tick began. Nothing but a full tick moves it.
    since: datetime
    looked_at: datetime
    seen: Seen
    #: The ledger as that tick left it.
    ledger: str

    def to_json(self) -> dict[str, Any]:
        """The times only, for reports."""
        return {"since": iso(self.since), "looked_at": iso(self.looked_at)}


def load_rest(ledger: Ledger) -> RestMark | None:
    """The mark of a machine at rest. One that nobody can read is none."""
    try:
        data = json.loads(ledger.get_meta(REST_KEY) or "null")
        if data is None:
            return None
        return RestMark(
            since=when(data["since"]),
            looked_at=when(data["looked_at"]),
            seen=Seen(**{part.name: str(data["seen"][part.name]) for part in _PARTS}),
            ledger=str(data["ledger"]),
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


@dataclass
class RestDesk:
    """The rest of one machine (the caller holds the ledger's lock)."""

    ledger: Ledger
    bob: RestBob
    config: BobSaseConfig
    admission: Admission
    reach: ReachDesk
    reads: RunReads
    env: Mapping[str, str] | None = None
    #: When this run looked, and what it saw. ``None`` when the look failed.
    _at: datetime | None = field(default=None, init=False)
    _seen: Seen | None = field(default=None, init=False)
    _data_version: int = field(default=0, init=False)

    # ------------------------------------------------------------------ #
    # What the tick asks
    # ------------------------------------------------------------------ #

    def look(self) -> bool:
        """Look, and say whether this tick may stop here. If not, the mark is gone."""
        self._at = at = self.ledger.now()
        self._data_version = self.ledger.data_version
        mark = load_rest(self.ledger)
        try:
            self._seen = seen = self._look()
            rests = mark is not None and self._may_go_on(mark, seen, at)
        except Exception:
            # Whatever went wrong, a full tick meets it where it is handled.
            rests = False
        if mark is None or not rests:
            self.ledger.clear_meta(REST_KEY)
            return False
        assert self._seen is not None
        # From before the tags were asked for, so a change since then shows next time.
        self._save(replace(mark, looked_at=at, seen=self._seen))
        if self._intake_is_on():
            # Nobody waited for a tag that comes later (:mod:`bob_sase.start_times`).
            self.ledger.set_meta(READ_AT_KEY, iso(at))
        return True

    def settle(
        self, outcome: str, counts: Mapping[str, int], reads: Mapping[str, int]
    ) -> None:
        """Leave a mark after a full tick, if nothing was to do and nothing is left."""
        if (
            self._seen is None
            or self._at is None
            or outcome != "no_op"
            or not counts.get("reported")
            or any(count for key, count in counts.items() if key not in _STILL)
            or reads.get(STORES_FAILED)
            or self.reads.restless
            # Someone else wrote while harvest had lent out the lock.
            or self.ledger.data_version != self._data_version
            or not self._is_quiet()
        ):
            return
        self._save(RestMark(self._at, self._at, self._seen, self._ledger_digest()))

    def forget(self) -> None:
        """Clear the mark on a machine that is not to rest."""
        self.ledger.clear_meta(REST_KEY)

    def _save(self, mark: RestMark) -> None:
        record = {**mark.to_json(), "seen": asdict(mark.seen), "ledger": mark.ledger}
        self.ledger.set_meta(REST_KEY, json.dumps(record, sort_keys=True))

    # ------------------------------------------------------------------ #
    # Whether nothing is left
    # ------------------------------------------------------------------ #

    def _is_quiet(self) -> bool:
        """Whether the ledger holds nothing that a later tick has to go on with."""
        if self.ledger.observations():
            return False  # A tag has to settle, waits, or was refused.
        if not all(map(_is_at_rest, self.ledger.requests())):
            return False
        if self.reach.waiting() or self.reach.updates.unfinished():
            return False
        return not self._late_links_are_due(self.ledger.now())

    # ------------------------------------------------------------------ #
    # Whether nothing changed
    # ------------------------------------------------------------------ #

    def _may_go_on(self, mark: RestMark, seen: Seen, at: datetime) -> bool:
        age = at - mark.since
        if (
            self.ledger.was_contended
            # A mark from the future says that the clock was wrong.
            or not timedelta(0) <= age
            or age >= timedelta(seconds=self.config.dispatch.rest_seconds)
            or age + NEXT_TICK >= _report_lasts()
            or self._late_links_are_due(at)
            # The lane can save an edit without touching the request.
            or self.reach.waiting()
            or self._ledger_digest() != mark.ledger
            or replace(seen, agent_files=mark.seen.agent_files) != mark.seen
        ):
            return False
        return (
            seen.agent_files == mark.seen.agent_files
            or not self._intake_is_on()
            or self._tags_are_known()
        )

    def _intake_is_on(self) -> bool:
        return self.config.dispatch.enabled and self.ledger.active_trip() is None

    def _late_links_are_due(self, at: datetime) -> bool:
        if not self.config.linked_tasks.enabled:
            return False
        late = load_late_check(self.ledger)
        return (
            late is None
            or late.finished_at is None  # Beads are left from the last tick.
            or at - late.started_at >= CHECK_EVERY
        )

    def _tags_are_known(self) -> bool:
        """Whether this machine's tagged tasks are just those of the baseline.

        There was no observation when the rest began, so any other tag is new. One from
        the baseline that went away has to be seen gone, or it could never come back.
        """
        if self.ledger.baseline_taken_at() is None:
            return False
        report = self.bob.requests()
        if report.warnings:
            return False
        tagged = {
            (line.locator, line.occurrence)
            for line in report.requests
            if line.mode is not None and owner_of(line).owned
        }
        return tagged == {
            (entry.locator, entry.occurrence) for entry in self.ledger.baseline()
        }

    # ------------------------------------------------------------------ #
    # The look
    # ------------------------------------------------------------------ #

    def _look(self) -> Seen:
        """Read everything that a mark compares. Raises when any of it is unreadable."""
        listed = self.bob.list_agents()
        if listed.warnings:
            raise _NoAnswerError("bob skipped a note")
        requests = self.ledger.requests()
        vault, agent_files = self._files(listed.agents, requests)
        return Seen(
            vault=_digest(vault),
            agent_files=_digest(agent_files),
            cards=_digest(self._cards(listed.agents, requests)),
            admission=_digest(self._admission(listed.agents)),
            index=_digest(_index_files()),
            config=_digest(
                [self.config.summary(), host_slug(self.env), _config_file(self._env)]
            ),
        )

    @property
    def _env(self) -> Mapping[str, str]:
        """The environment that bob runs in."""
        return os.environ if self.env is None else self.env

    def _files(
        self, notes: Iterable[AgentNote], requests: Iterable[Request]
    ) -> tuple[list[_File], list[_File]]:
        """The vault's files without the listed agent notes, and those."""
        root = vault_dir(self.env)
        notes = list(notes)
        listed = {note.path for note in notes if note.path}
        # An edit or a cancel has to wake the tick, also where a task stands in one.
        with_task = _notes_with_tasks(notes, requests)
        listed = {path for path in listed if not with_task & set(_names_of(path))}
        ordinary: list[_File] = []
        agents: list[_File] = []
        for file in _markdown_files(root):
            (agents if file[0] in listed else ordinary).append(file)
        for folder, suffix in _QUEUES:
            ordinary += _files_in(root, folder, suffix)
        ordinary += _facts(root / _TASK_SETTINGS, _TASK_SETTINGS)
        return sorted(ordinary), sorted(agents)

    def _cards(
        self, notes: Iterable[AgentNote], requests: Iterable[Request]
    ) -> list[Any]:
        """All that bob says about the agent notes that a full tick acts on."""
        requests = list(requests)
        beads = {request.bead_id for request in requests}
        ids = {request.request_id for request in requests}
        host = host_slug(self.env)
        return sorted(
            (note.stem, json.dumps(note.raw, sort_keys=True, default=str))
            for note in notes
            if note.stem in beads
            or note.request in ids
            or (note.is_logged and note.log_settled_at is None)
            or (
                note.is_active
                and note.origin is not None
                and note.origin != "dispatch"
                and note.host in (None, "", host)
            )
        )

    def _admission(self, notes: Iterable[AgentNote]) -> list[Any]:
        """What the next report would say, and whether SASE's journal is paused."""
        unreviewed = sum(note.state in UNREVIEWED_STATES for note in notes)
        return [bool(self.admission.status().get("paused", False)), unreviewed]

    def _ledger_digest(self) -> str:
        ledger = self.ledger
        trip = ledger.active_trip()
        meta = (LAUNCH_AUTHORITY_KEY, LAUNCH_ROLLBACK_KEY, LAST_LANE_KEY)
        return _digest(
            [
                sorted(
                    (request.request_id, request.state.value, iso(request.updated_at))
                    for request in ledger.requests()
                ),
                len(ledger.observations()),
                None if trip is None else trip.id,
                [ledger.get_meta(key) for key in meta],
            ]
        )


def _is_at_rest(request: Request) -> bool:
    """Whether nothing but a change from outside can move the request on."""
    if request.bead_settled == CANCELING:
        return False  # Logging a failed run can leave this on an ended one, too.
    if request.is_terminal:
        return True
    return (
        request.bead_id is not None
        and request.mode != "research"
        and request.cancel_seen_at is None
        and (
            request.state is S.LAUNCHED
            or (request.state is S.REVOKED and request.bead_settled == "ready")
        )
    )


def _report_lasts() -> timedelta:
    """How long SASE trusts an admission report. Its grants wait after that."""
    from sase.bead.config import get_approved_launch_report_max_age_seconds

    return timedelta(seconds=get_approved_launch_report_max_age_seconds())


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #


def _names_of(address: str) -> Iterator[str]:
    """How a link may name the note of ``address``: by its path and by its stem."""
    note = address.strip().removeprefix("[[").partition("#")[0].strip().casefold()
    note = note.removesuffix(".md")
    if note:
        yield note
        yield note.rpartition("/")[2]


def _notes_with_tasks(
    notes: Iterable[AgentNote], requests: Iterable[Request]
) -> set[str]:
    """The names of the notes that hold the task of an unfinished request."""
    tasks = {note.stem: note.task for note in notes if note.task}
    return {
        name
        for request in requests
        if not request.is_terminal
        for address in (request.anchor, tasks.get(request.bead_id or ""))
        if address
        for name in _names_of(address)
    }


def _markdown_files(root: Path) -> Iterator[_File]:
    """Every note that bob may read. A folder that cannot be listed raises.

    Bob follows no link and skips hidden folders, too.
    """
    folders = [""]
    while folders:
        prefix = folders.pop()
        with os.scandir(root / prefix) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    if not entry.name.startswith("."):
                        folders.append(f"{prefix}{entry.name}/")
                elif entry.name.casefold().endswith(".md"):
                    found = entry.stat(follow_symlinks=False)
                    yield _file(f"{prefix}{entry.name}", found)


def _files_in(root: Path, folder: str, suffix: str) -> list[_File]:
    """The files of an optional folder."""
    try:
        with os.scandir(root / folder) as entries:
            return [
                _file(f"{folder}/{entry.name}", entry.stat())
                for entry in entries
                if entry.name.endswith(suffix)
            ]
    except FileNotFoundError:
        return []


def _facts(path: Path, name: str) -> list[_File]:
    """One optional file."""
    try:
        return [_file(name, path.stat())]
    except FileNotFoundError:
        return []


def _file(name: str, found: os.stat_result) -> _File:
    return (
        name,
        found.st_mtime_ns,
        found.st_ctime_ns,
        found.st_size,
        found.st_ino,
    )


def _index_files() -> list[tuple[int, int, int]]:
    """SASE's agent index. Without one, nobody knows who is at work.

    A write goes to the ``-wal`` file first. Readers leave an empty one behind.
    """
    from sase.core.agent_scan_facade import default_agent_artifact_index_path

    index = Path(default_agent_artifact_index_path())
    found = [index.stat()]
    try:
        log = index.with_name(f"{index.name}-wal").stat()
    except FileNotFoundError:
        pass
    else:
        found += [log] if log.st_size else []
    return [(item.st_mtime_ns, item.st_size, item.st_ino) for item in found]


def _config_file(env: Mapping[str, str]) -> list[_File]:
    """Bob's own configuration, which names the machine that owns a task."""
    named = env.get("BOB_CONFIG_FILE", "").strip()
    if named:
        path = Path(named)
    else:
        home = env.get("XDG_CONFIG_HOME", "").strip() or "~/.config"
        path = Path(home) / "bob" / "config.yml"
    return _facts(path.expanduser(), str(path))


def _digest(value: object) -> str:
    text = json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


_PARTS: Final = fields(Seen)


__all__ = [
    "LOOK_STEP",
    "REST_KEY",
    "REST_REASON",
    "RestBob",
    "RestDesk",
    "RestMark",
    "Seen",
    "load_rest",
]
