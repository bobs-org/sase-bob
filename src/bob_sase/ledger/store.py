"""The dispatch ledger store: one sqlite database behind one writer lock.

See :mod:`bob_sase.ledger` for what the ledger holds and the rules it keeps.
"""

from __future__ import annotations

import fcntl
import os
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Final, Literal

from bob_sase.ledger.rows import (
    CLAIM_SOURCES,
    BaselineEntry,
    LinkedTarget,
    LiveCopy,
    LiveNote,
    LiveText,
    Observation,
    ObservedLine,
    Request,
    Reservation,
    TaskSwarm,
    Trip,
    aware,
    default_request_id,
    iso,
    ledger_path,
    lock_path,
    maybe_when,
    new_york_day,
    request_digest,
    request_fingerprint,
    run_lock_path,
    state_of,
    turn_path,
    utc_now,
    when,
)
from bob_sase.ledger.schema import SCHEMA_VERSION, migrate, schema_version
from bob_sase.ledger.states import (
    LAUNCH_FAILURES,
    OBSERVATION_FLOW,
    REQUEST_FLOW,
    IllegalTransitionError,
    LedgerError,
    LedgerState,
    StaleStateError,
    check_transition,
)
from bob_sase.models import ACTIVE_AGENT_STATES, AgentRequest
from bob_sase.scan import Destination
from bob_sase.task_types import BOB_MODES
from bob_sase.visibility import Visibility

BUSY_TIMEOUT_SECONDS: Final = 5.0
#: sqlite ``PRAGMA synchronous`` modes :meth:`Ledger.connect` accepts.
Synchronous = Literal["FULL", "NORMAL", "OFF"]
SYNCHRONOUS_MODES: Final = ("FULL", "NORMAL", "OFF")

Clock = Callable[[], datetime]
S = LedgerState
_BASELINE_KEY: Final = "baseline_taken_at"
#: Follow-through facts :meth:`Ledger.annotate` may record. Never a state,
#: a reason, or an identity: those move only by compare-and-set transitions.
ANNOTATIONS: Final = frozenset(
    {
        "gate_state",
        "launch_submitted_at",
        "launch_proc_id",
        "launch_acked_at",
        "note_state",
        "note_reason",
        "note_observed_at",
        "note_facts",
        "bead_settled",
        "grant_state",
        "granted_at",
        "redo_change_id",
        "lead_agent",
        "note_progress",
        "report_artifact",
        "gate_notification_id",
        "note_gate_id",
        "plan_question",
        "mirror_digest",
        "gate_only",
        "cancel_seen_at",
        "admitted_at",
        "contributions_digest",
        "contributions_open",
    }
)
#: Which path may launch a request. ``gate`` until the handoff phase commits
#: a switch to ``approved``. Anything else disables launch decisions.
LAUNCH_AUTHORITY_KEY: Final = "launch_authority"
LAUNCH_AUTHORITIES: Final = frozenset({"gate", "approved"})
#: Durable fence while a rollback drains approved-launch grants.
LAUNCH_ROLLBACK_KEY: Final = "launch_rollback"
#: The agent-note state a claim writes (``bob agents bind --state claimed``).
CLAIMED_NOTE: Final = "claimed"
#: The states a request can have when :meth:`Ledger.take_over` gives it a new worker.
_TAKEN_OVER_FROM: Final = frozenset({S.LAUNCHED, S.DECLINED, S.FAILED})


class LedgerBusyError(LedgerError):
    """Another process holds the ledger's writer lock."""

    code: Final = "busy"


class DigestCollisionError(LedgerError):
    """A fresh request ID (or its ``digest12``) is already in the ledger."""


#: How often a waiting writer retries the lock.
LOCK_POLL_SECONDS: Final = 0.25


class WriterLock:
    """The ledger's exclusive writer ``flock``, which its holder can lend out.

    ``flock`` keeps no queue. A long run that let go of the lock and took it right back
    would win every time, so a waiter first takes a second lock, the *turn*, and holds
    it until it has the first. Whoever wants the lock back has to wait for the turn,
    too.
    """

    def __init__(
        self,
        env: Mapping[str, str] | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.path = lock_path(env)
        self._turn_path = turn_path(env)
        self._sleep = sleep
        self._fd: int | None = None
        #: Whether somebody else ever had the lock when this one wanted it.
        self.contended = False

    @property
    def held(self) -> bool:
        return self._fd is not None

    def take(self, wait_seconds: float = 0.0) -> None:
        """Take the lock, or raise busy. Without a wait, this is one try."""
        deadline = time.monotonic() + max(wait_seconds, 0.0)
        if wait_seconds <= 0:
            self._fd = self._poll(self.path, deadline)
            return
        turn = self._poll(self._turn_path, deadline)
        try:
            self._fd = self._poll(self.path, deadline)
        finally:
            os.close(turn)

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def _poll(self, path: Path, deadline: float) -> int:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fd
                except BlockingIOError as exc:
                    self.contended = True
                    if time.monotonic() >= deadline:
                        raise LedgerBusyError(
                            "another process holds the dispatch ledger lock",
                            hint="another dispatch run is at work; try again shortly",
                        ) from exc
                self._sleep(LOCK_POLL_SECONDS)
        except BaseException:
            os.close(fd)
            raise


# --------------------------------------------------------------------------- #
# The ledger
# --------------------------------------------------------------------------- #


class Ledger:
    """A migrated ledger connection. Writers must hold :func:`writer_lock`."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        clock: Clock | None = None,
        new_request_id: Callable[[], str] | None = None,
        lock: WriterLock | None = None,
    ) -> None:
        self._conn = conn
        self._clock = clock or utc_now
        self._new_request_id = new_request_id or default_request_id
        self._lock = lock

    @classmethod
    def connect(
        cls,
        path: Path,
        *,
        clock: Clock | None = None,
        new_request_id: Callable[[], str] | None = None,
        synchronous: Synchronous = "FULL",
        lock: WriterLock | None = None,
    ) -> Ledger:
        """Open (creating and migrating) the ledger at ``path``.

        ``synchronous`` stays ``FULL`` outside tests: a committed reservation
        must survive a power loss, or the next tick could draw a second
        request ID (and so draft a second bead) for the same tag.
        """
        if synchronous not in SYNCHRONOUS_MODES:
            raise ValueError(f"unknown sqlite synchronous mode {synchronous!r}")
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, isolation_level=None, timeout=BUSY_TIMEOUT_SECONDS)
        try:
            conn.row_factory = sqlite3.Row
            mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise LedgerError(f"the dispatch ledger could not use WAL ({mode})")
            conn.execute(f"PRAGMA synchronous = {synchronous}")
            conn.execute("PRAGMA foreign_keys = ON")
            migrate(conn)
        except BaseException:
            conn.close()
            raise
        return cls(conn, clock=clock, new_request_id=new_request_id, lock=lock)

    def close(self) -> None:
        self._conn.close()

    @property
    def schema_version(self) -> int:
        return schema_version(self._conn)

    @property
    def data_version(self) -> int:
        """A number that changes when anybody else commits to this ledger.

        What this connection writes itself does not change it.
        """
        return int(self._conn.execute("PRAGMA data_version").fetchone()[0])

    @property
    def was_contended(self) -> bool:
        """Whether this run had to wait for the writer lock."""
        return self._lock is not None and self._lock.contended

    def now(self) -> datetime:
        return aware(self._clock())

    @contextmanager
    def lent(self, wait_seconds: float | Callable[[], float]) -> Iterator[set[str]]:
        """Let other processes write while the body runs, then take the lock back.

        The set is filled at the end with the IDs of the requests that they made or
        changed. What this run knows about those, or has read about their beads, is out
        of date: the bead of a new request is not even there yet. A request of which
        only ``updated_at`` moved did not change: that is a mere sighting.

        ``wait_seconds`` is how long to wait for the lock, or a function that says so
        once the body is done. Raises
        :class:`LedgerBusyError` when the lock does not come back in time, and from then
        on this ledger refuses to write. A ledger that was opened without the lock has
        nothing to lend.
        """
        changed: set[str] = set()
        if self._lock is None:
            yield changed
            return
        before = {request.request_id: request for request in self.requests()}
        self._lock.release()
        try:
            yield changed
        finally:
            self._lock.take(wait_seconds() if callable(wait_seconds) else wait_seconds)
        for request in self.requests():
            known = before.get(request.request_id)
            if (
                known is None
                or replace(known, updated_at=request.updated_at) != request
            ):
                changed.add(request.request_id)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        if self._lock is not None and not self._lock.held:
            raise LedgerBusyError("this run no longer holds the dispatch ledger lock")
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def _one(self, sql: str, *args: Any) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self._conn.execute(sql, args).fetchone()
        return row

    # ------------------------------------------------------------------ #
    # Observations
    # ------------------------------------------------------------------ #

    def observe(
        self, line: ObservedLine, *, arrived_at: datetime | None = None
    ) -> Observation:
        """Record one sighting of a tagged line.

        A new ``intent_digest`` restarts the settle clock (back to
        ``observed``), except on a line already handed to a request: that row
        keeps its request and only records the new digest, for the caller to
        recheck against the original reservation.

        ``arrived_at`` is when the news came to this machine, if that is known to be
        earlier than now. An edit does not make the tag any newer, unless it answers a
        refusal or comes while the task waits for another one.
        """
        at = iso(self.now())
        arrived = at if arrived_at is None else iso(arrived_at)
        with self._write() as conn:
            row = self._one(
                "SELECT * FROM observations WHERE locator = ? AND occurrence = ?",
                line.locator,
                line.occurrence,
            )
            if row is None:
                conn.execute(
                    "INSERT INTO observations (locator, occurrence, residence, "
                    "intent_digest, state, sightings, first_seen, last_seen, "
                    "state_since, arrived_at) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
                    (
                        line.locator,
                        line.occurrence,
                        line.residence,
                        line.intent_digest,
                        S.OBSERVED,
                        at,
                        at,
                        at,
                        arrived,
                    ),
                )
            elif row["intent_digest"] != line.intent_digest and (
                row["state"] != S.RESERVED
            ):
                conn.execute(
                    "UPDATE observations SET residence = ?, intent_digest = ?, "
                    "state = ?, reason = NULL, sightings = 1, first_seen = ?, "
                    "last_seen = ?, state_since = ?, arrived_at = ? WHERE id = ?",
                    (
                        line.residence,
                        line.intent_digest,
                        S.OBSERVED,
                        at,
                        at,
                        at,
                        arrived if _is_held(row) else row["arrived_at"],
                        row["id"],
                    ),
                )
            else:
                conn.execute(
                    "UPDATE observations SET residence = ?, intent_digest = ?, "
                    "sightings = sightings + 1, last_seen = ? WHERE id = ?",
                    (line.residence, line.intent_digest, at, row["id"]),
                )
        found = self.observation_at(line.locator, line.occurrence)
        assert found is not None
        return found

    def observation(self, observation_id: int) -> Observation | None:
        row = self._one("SELECT * FROM observations WHERE id = ?", observation_id)
        return None if row is None else Observation.from_row(row)

    def observation_at(self, locator: str, occurrence: int) -> Observation | None:
        row = self._one(
            "SELECT * FROM observations WHERE locator = ? AND occurrence = ?",
            locator,
            occurrence,
        )
        return None if row is None else Observation.from_row(row)

    def observations(self, *states: LedgerState) -> tuple[Observation, ...]:
        rows = self._conn.execute("SELECT * FROM observations ORDER BY id")
        found = (Observation.from_row(row) for row in rows)
        return tuple(obs for obs in found if not states or obs.state in states)

    def transition_observation(
        self,
        observation_id: int,
        *,
        expect: LedgerState,
        to: LedgerState,
        reason: str | None = None,
        locator: str | None = None,
        occurrence: int | None = None,
        block_id: str | None = None,
    ) -> Observation:
        """Compare-and-set one observation's state.

        Moving to ``anchored`` records the block ID and may re-key the row to
        its anchored ``locator`` and ``occurrence``. A tag that was refused or that
        waited for another task arrives anew. Moving back to
        ``observed`` restarts the settle clock. :meth:`reserve` is the only
        way to ``reserved``.
        """
        if to is S.RESERVED:
            raise IllegalTransitionError("only reserve() moves an observation there")
        if expect is S.RESERVED and to is S.OBSERVED:
            raise IllegalTransitionError("only withdraw() restarts a reservation")
        at = iso(self.now())
        with self._write() as conn:
            row = self._one("SELECT * FROM observations WHERE id = ?", observation_id)
            if row is None:
                raise LedgerError(f"no observation {observation_id}")
            current = state_of(row["state"])
            if current is not expect:
                raise StaleStateError(
                    f"observation {observation_id} is {current}, not {expect}"
                )
            check_transition(OBSERVATION_FLOW, current, to, reason=reason)
            values: dict[str, Any] = {"state": to, "reason": reason}
            if to is not current:
                values["state_since"] = at
            if to is S.OBSERVED:
                values.update(sightings=1, first_seen=at, last_seen=at)
            if to is S.ANCHORED:
                if not (block_id or row["block_id"]):
                    raise IllegalTransitionError("anchored needs the block ID")
                values["block_id"] = block_id or row["block_id"]
                values["locator"] = locator or row["locator"]
                values["occurrence"] = (
                    row["occurrence"] if occurrence is None else occurrence
                )
                if _is_held(row):
                    # It could not start before now, however old the tag is.
                    values["arrived_at"] = at
            self._update(conn, "observations", "id", observation_id, current, values)
        found = self.observation(observation_id)
        assert found is not None
        return found

    def record_warning(self, obs: Observation, text: str | None) -> None:
        """Remember a successful warning write or clear on this handoff."""
        with self._write() as conn:
            result = conn.execute(
                "UPDATE observations SET reason = ? "
                "WHERE id = ? AND state = ? AND request_id = ?",
                (text, obs.id, S.RESERVED, obs.request_id),
            )
            if not result.rowcount:
                raise StaleStateError(f"observation {obs.id} changed")

    def forget(self, observation_id: int, *, expect: LedgerState) -> bool:
        """Drop one observation still in ``expect`` (its tag is gone).

        False when the row is already gone; a row that moved on raises
        :class:`StaleStateError`.
        """
        with self._write() as conn:
            row = self._one(
                "SELECT state FROM observations WHERE id = ?", observation_id
            )
            if row is None:
                return False
            if state_of(row["state"]) is not expect:
                raise StaleStateError(
                    f"observation {observation_id} is {row['state']}, not {expect}"
                )
            conn.execute("DELETE FROM observations WHERE id = ?", (observation_id,))
        return True

    def forget_unseen(self, since: datetime) -> tuple[Observation, ...]:
        """Drop every observation not seen since ``since`` (its tag is gone)."""
        cutoff = iso(since)
        with self._write() as conn:
            rows = conn.execute(
                "SELECT * FROM observations WHERE last_seen < ? ORDER BY id",
                (cutoff,),
            ).fetchall()
            conn.execute("DELETE FROM observations WHERE last_seen < ?", (cutoff,))
        return tuple(Observation.from_row(row) for row in rows)

    # ------------------------------------------------------------------ #
    # First-enable baseline
    # ------------------------------------------------------------------ #

    def baseline_taken_at(self) -> datetime | None:
        row = self._one("SELECT value FROM meta WHERE key = ?", _BASELINE_KEY)
        return None if row is None else when(row["value"])

    def take_baseline(self, lines: Iterable[ObservedLine]) -> bool:
        """Record every tag present now, once ever; False when already taken."""
        at = iso(self.now())
        with self._write() as conn:
            if self._one("SELECT 1 FROM meta WHERE key = ?", _BASELINE_KEY):
                return False
            conn.executemany(
                "INSERT OR REPLACE INTO baseline (locator, occurrence, residence, "
                "intent_digest, recorded_at) VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        line.locator,
                        line.occurrence,
                        line.residence,
                        line.intent_digest,
                        at,
                    )
                    for line in lines
                ],
            )
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)", (_BASELINE_KEY, at)
            )
        return True

    def baseline(self) -> tuple[BaselineEntry, ...]:
        rows = self._conn.execute("SELECT * FROM baseline ORDER BY locator, occurrence")
        return tuple(
            BaselineEntry(
                locator=row["locator"],
                occurrence=row["occurrence"],
                residence=row["residence"],
                intent_digest=row["intent_digest"],
                recorded_at=when(row["recorded_at"]),
            )
            for row in rows
        )

    def drop_baseline(self, keys: Iterable[tuple[str, int]]) -> int:
        """Forget baselined tags (by locator and occurrence) that went away."""
        with self._write() as conn:
            dropped = 0
            for locator, occurrence in keys:
                cursor = conn.execute(
                    "DELETE FROM baseline WHERE locator = ? AND occurrence = ?",
                    (locator, occurrence),
                )
                dropped += cursor.rowcount
        return dropped

    # ------------------------------------------------------------------ #
    # Requests
    # ------------------------------------------------------------------ #

    def reserve(
        self,
        observation_id: int,
        *,
        destination: Destination,
        visibility: Visibility,
        fingerprint: str,
        supersedes: str | None = None,
        mode: str = "direct",
        sase_block_digest: str | None = None,
        requires_cmdsub_gate: bool = False,
        bead_size: str | None = None,
        research_linker: bool = False,
        swarm: TaskSwarm | None = None,
    ) -> Reservation:
        """Hand an anchored observation to a request, in one transaction.

        - No generation yet for its anchored block: draw a request ID,
          record generation 1, and count it for today's New York day.
        - A current generation exists: the line belongs to it (no new ID and
          no count), unless ``supersedes`` names that generation, which must
          then be terminal (a re-tag or restart after withdrawal).
        - Replaying a reserve returns the request it already made.

        Raises :class:`DigestCollisionError` when the fresh ID or its
        ``digest12`` is taken, and leaves the ledger unchanged.
        """
        now = self.now()
        at, day = iso(now), new_york_day(now)
        with self._write() as conn:
            row = self._one("SELECT * FROM observations WHERE id = ?", observation_id)
            if row is None:
                raise LedgerError(f"no observation {observation_id}")
            obs = Observation.from_row(row)
            if obs.state is S.RESERVED and obs.request_id is not None:
                prior = self.request(obs.request_id)
                assert prior is not None
                return Reservation(prior, created=False)
            if obs.state is not S.ANCHORED or obs.block_id is None:
                raise StaleStateError(
                    f"observation {observation_id} is {obs.state}, not anchored"
                )
            current = self.current_request(obs.locator)
            if current is not None and supersedes is None:
                self._hand_off(conn, obs, current.request_id, at)
                return Reservation(current, created=False)
            made = self._insert_request(
                conn,
                anchor=obs.locator,
                block_id=obs.block_id,
                residence=obs.residence,
                intent_digest=obs.intent_digest,
                generation=self._generation(obs.locator, current, supersedes),
                destination=destination,
                visibility=visibility,
                fingerprint=fingerprint,
                at=at,
                day=day,
                counted=True,
                mode=mode,
                sase_block_digest=sase_block_digest,
                requires_cmdsub_gate=requires_cmdsub_gate,
                bead_size=bead_size,
                research_linker=research_linker,
                tag_arrived_at=obs.arrived_at,
                swarm=swarm,
            )
            self._hand_off(conn, obs, made.request.request_id, at)
            return made

    @staticmethod
    def _generation(
        anchor: str, current: Request | None, supersedes: str | None
    ) -> int:
        """A new generation must explicitly name its terminal predecessor."""
        if current is None and supersedes is None:
            return 1
        if current is not None and supersedes is None and not current.is_terminal:
            raise IllegalTransitionError("cannot attach over an active generation")
        if current is None or current.request_id != supersedes:
            raise StaleStateError(
                f"{supersedes} is not the current generation of {anchor}"
            )
        if not current.is_terminal:
            raise IllegalTransitionError(
                f"generation {current.generation} of {anchor} is "
                f"still {current.state}; only a terminal one is superseded"
            )
        return current.generation + 1

    def reserve_attached(
        self,
        *,
        anchor: str,
        block_id: str,
        residence: str,
        intent_digest: str,
        destination: Destination,
        visibility: Visibility,
        claim_source: str,
        worker_agent: str,
        worker_run: str,
        lead_agent: str | None = None,
        mode: str = "direct",
        supersedes: str | None = None,
        fingerprint: str | None = None,
        sase_block_digest: str | None = None,
        requires_cmdsub_gate: bool = False,
        bead_size: str | None = None,
        research_linker: bool = False,
    ) -> Reservation:
        """Reserve an anchored task for an existing worker, uncounted for the day.

        Callers resume interrupted claims via the active request. Never adopt
        an existing generation here, even if the anchor or worker name matches.
        """
        if claim_source not in CLAIM_SOURCES or claim_source == "intake":
            raise LedgerError("attached claims require a macro, skill or cli source")
        if not all(
            part.strip() for part in (anchor, block_id, worker_agent, worker_run)
        ):
            raise LedgerError(
                "attached claims require an anchor, block, worker and run"
            )
        if mode not in BOB_MODES:
            raise LedgerError("unknown attached claim mode")
        now = self.now()
        with self._write() as conn:
            current = self.current_request(anchor)
            return self._insert_request(
                conn,
                anchor=anchor,
                block_id=block_id,
                residence=residence,
                intent_digest=intent_digest,
                generation=self._generation(anchor, current, supersedes),
                destination=destination,
                visibility=visibility,
                fingerprint=fingerprint
                or request_fingerprint(
                    intent_digest=intent_digest,
                    destination=destination,
                    visibility=visibility,
                    mode=mode,
                    sase_block_digest=sase_block_digest,
                    requires_cmdsub_gate=requires_cmdsub_gate,
                ),
                at=iso(now),
                day=new_york_day(now),
                counted=False,
                mode=mode,
                claim_source=claim_source,
                worker_agent=worker_agent,
                worker_run=worker_run,
                lead_agent=lead_agent,
                sase_block_digest=sase_block_digest,
                requires_cmdsub_gate=requires_cmdsub_gate,
                bead_size=bead_size,
                research_linker=research_linker,
            )

    def reserve_redo(
        self,
        prior: Request,
        *,
        destination: Destination,
        visibility: Visibility,
        fingerprint: str,
        change_id: str,
        sase_block_digest: str | None = None,
        requires_cmdsub_gate: bool | None = None,
        bead_size: str | None = None,
        research_linker: bool | None = None,
        mode: str | None = None,
        swarm: TaskSwarm | None = None,
    ) -> Reservation:
        """Reserve generation N+1 for a redo change request, idempotently.

        The prior generation must be the current one for its anchor and
        terminal; the new row carries ``generation = prior.generation + 1``
        and ``redo_change_id = change_id``. A second call with the same
        ``change_id`` reuses the generation that already carries it, so a
        crash after reserve, draft, or claim converges instead of minting
        another generation.
        """
        now = self.now()
        at, day = iso(now), new_york_day(now)
        with self._write() as conn:
            current = self.current_request(prior.anchor)
            generation = self._generation(prior.anchor, current, prior.request_id)
            existing = self._one(
                "SELECT * FROM requests WHERE redo_change_id = ?", change_id
            )
            if existing is not None:
                found = Request.from_row(existing)
                return Reservation(found, created=False)
            return self._insert_request(
                conn,
                anchor=prior.anchor,
                block_id=prior.block_id,
                residence=prior.residence,
                intent_digest=prior.intent_digest,
                generation=generation,
                destination=destination,
                visibility=visibility,
                fingerprint=fingerprint,
                at=at,
                day=day,
                counted=True,
                mode=prior.mode if mode is None else mode,
                redo_change_id=change_id,
                sase_block_digest=sase_block_digest,
                requires_cmdsub_gate=(
                    prior.requires_cmdsub_gate
                    if requires_cmdsub_gate is None
                    else requires_cmdsub_gate
                ),
                bead_size=prior.bead_size if bead_size is None else bead_size,
                research_linker=(
                    prior.research_linker
                    if research_linker is None
                    else research_linker
                ),
                swarm=swarm,
            )

    def _insert_request(
        self,
        conn: sqlite3.Connection,
        *,
        anchor: str,
        block_id: str,
        residence: str,
        intent_digest: str,
        generation: int,
        destination: Destination,
        visibility: Visibility,
        fingerprint: str,
        at: str,
        day: date,
        counted: bool,
        mode: str,
        redo_change_id: str | None = None,
        claim_source: str = "intake",
        worker_agent: str | None = None,
        worker_run: str | None = None,
        lead_agent: str | None = None,
        sase_block_digest: str | None = None,
        requires_cmdsub_gate: bool = False,
        bead_size: str | None = None,
        research_linker: bool = False,
        tag_arrived_at: datetime | None = None,
        swarm: TaskSwarm | None = None,
    ) -> Reservation:
        """Draw one identity inside the caller's transaction.

        ``counted`` adds it to the day's request count; attached claims do not.
        """
        request_id = self._new_request_id()
        digest12 = request_digest(request_id)
        if self._one(
            "SELECT 1 FROM requests WHERE request_id = ? OR digest12 = ?",
            request_id,
            digest12,
        ):
            raise DigestCollisionError(
                f"request digest {digest12} is already taken",
                hint="hold the request; never reuse another request's digest",
            )
        conn.execute(
            "INSERT INTO requests (request_id, digest12, anchor, generation, "
            "block_id, residence, intent_digest, project_key, project_name, "
            "visibility, fingerprint, budget_day, state, created_at, "
            "state_since, updated_at, redo_change_id, mode, claim_source, "
            "worker_agent, worker_run, lead_agent, sase_block_digest, "
            "requires_cmdsub_gate, bead_size, research_linker, tag_arrived_at, "
            "swarm_fingerprint, swarm_owner, swarm_agents, swarm_asks) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                request_id,
                digest12,
                anchor,
                generation,
                block_id,
                residence,
                intent_digest,
                destination.key,
                destination.name,
                visibility,
                fingerprint,
                day.isoformat(),
                S.RESERVED,
                at,
                at,
                at,
                redo_change_id,
                mode,
                claim_source,
                worker_agent,
                worker_run,
                lead_agent,
                sase_block_digest,
                int(requires_cmdsub_gate),
                bead_size,
                int(research_linker),
                None if tag_arrived_at is None else iso(tag_arrived_at),
                None if swarm is None else swarm.fingerprint,
                None if swarm is None else swarm.owner,
                0 if swarm is None else swarm.agents,
                0 if swarm is None else int(swarm.asks),
            ),
        )
        if counted:
            conn.execute(
                "INSERT INTO budget (ny_date, reservations) VALUES (?, 1) "
                "ON CONFLICT (ny_date) DO UPDATE SET reservations = reservations + 1",
                (day.isoformat(),),
            )
        made = self.request(request_id)
        assert made is not None
        return Reservation(made, created=True)

    def request_for_change(self, change_id: str) -> Request | None:
        """The generation minted for redo ``change_id``, if any."""
        try:
            row = self._one(
                "SELECT * FROM requests WHERE redo_change_id = ?", change_id
            )
        except Exception:
            return None
        return None if row is None else Request.from_row(row)

    def _hand_off(
        self, conn: sqlite3.Connection, obs: Observation, request_id: str, at: str
    ) -> None:
        values = {"state": S.RESERVED, "reason": None, "request_id": request_id}
        values["state_since"] = at
        self._update(conn, "observations", "id", obs.id, S.ANCHORED, values)

    def transition(
        self,
        request_id: str,
        *,
        expect: LedgerState,
        to: LedgerState,
        reason: str | None = None,
        bead_id: str | None = None,
        gate_request_id: str | None = None,
        enforced: bool | None = None,
    ) -> Request:
        """Compare-and-set one request's state.

        ``reason`` replaces the stored reason (``None`` clears it). Entering
        ``drafted`` needs a bead ID and entering ``gated`` a gate request ID
        (given now or recorded earlier); a request's bead never changes.
        Entering ``held`` remembers where it was held from, and only that
        state resumes it. Entering ``launching`` counts an attempt; leaving it
        for ``gated``, ``revoked``, or ``failed`` counts a failure. Entering
        ``claimed`` records that the claim wrote the agent note.
        """
        at = iso(self.now())
        with self._write() as conn:
            row = self._one("SELECT * FROM requests WHERE request_id = ?", request_id)
            if row is None:
                raise LedgerError(f"no request {request_id}")
            req = Request.from_row(row)
            if req.state is not expect:
                raise StaleStateError(
                    f"request {request_id} is {req.state}, not {expect}"
                )
            check_transition(
                REQUEST_FLOW, req.state, to, held_from=req.held_from, reason=reason
            )
            if bead_id is not None and req.bead_id not in (None, bead_id):
                raise IllegalTransitionError(
                    f"request {request_id} already has bead {req.bead_id}"
                )
            bead = bead_id or req.bead_id
            gate = gate_request_id or req.gate_request_id
            if to is S.DRAFTED and bead is None:
                raise IllegalTransitionError("drafted needs the bead ID")
            if to is S.GATED and gate is None:
                raise IllegalTransitionError("gated needs the gate request ID")
            values: dict[str, Any] = {
                "reason": reason,
                "bead_id": bead,
                "gate_request_id": gate,
                "updated_at": at,
            }
            if to is not req.state:
                values.update(state=to, state_since=at)
            if to is S.HELD and req.state is not S.HELD:
                values.update(held_from=req.state, held_since=at)
            elif to is not S.HELD:
                values.update(held_from=None, held_since=None)
            if to is S.LAUNCHING:
                values["launch_attempts"] = req.launch_attempts + 1
            if req.state is S.LAUNCHING and to in LAUNCH_FAILURES:
                values["failure_count"] = req.failure_count + 1
            if to is S.CLAIMED and req.note_state is None:
                values["note_state"] = CLAIMED_NOTE
            if to is S.CLAIMED and req.swarm is not None and req.lead_agent is None:
                # The claim confirmed the bead's ID, so the owner has its name now.
                values["lead_agent"] = f"{bead}.{req.swarm.owner}"
            if enforced is not None:
                values["enforced"] = int(bool(enforced))
            self._update(conn, "requests", "request_id", request_id, req.state, values)
        found = self.request(request_id)
        assert found is not None
        return found

    def withdraw(
        self,
        request_id: str,
        *,
        expect: LedgerState,
        reason: str,
        intent_digest: str | None = None,
        bead_id: str | None = None,
        note_state: str | None = None,
        closed: bool = False,
    ) -> Request:
        """Retire unused intake and give any remaining tag its first sighting."""
        at = iso(self.now())
        with self._write() as conn:
            req = self.request(request_id)
            if (
                req is None
                or req.state is not expect
                or not req.awaits_claim
                or req != self.current_request(req.anchor)
            ):
                raise StaleStateError(f"request {request_id} no longer awaits claim")
            if req.cancel_seen_at is not None and req.bead_settled != "canceling":
                raise IllegalTransitionError("cancellation is still settling")
            check_transition(REQUEST_FLOW, expect, S.DROPPED, reason=reason)
            if bead_id and req.bead_id not in (None, bead_id):
                raise IllegalTransitionError("withdrawal cannot change a bead ID")
            self._update(
                conn,
                "requests",
                "request_id",
                request_id,
                expect,
                {
                    "state": S.DROPPED,
                    "reason": reason,
                    "withdrawn": 1,
                    "updated_at": at,
                    "state_since": at,
                    "held_since": None,
                    "held_from": None,
                    "bead_id": bead_id or req.bead_id,
                    "note_state": note_state,
                    "bead_settled": "closed" if closed else None,
                },
            )
            if intent_digest is None:
                conn.execute(
                    "DELETE FROM observations WHERE request_id = ?", (request_id,)
                )
            else:
                check_transition(OBSERVATION_FLOW, S.RESERVED, S.OBSERVED)
                conn.execute(
                    "UPDATE observations SET state = ?, request_id = NULL, "
                    "reason = NULL, intent_digest = ?, sightings = 1, first_seen = ?, "
                    "last_seen = ?, state_since = ?, arrived_at = ? "
                    "WHERE request_id = ? AND state = ?",
                    (S.OBSERVED, intent_digest, at, at, at, at, request_id, S.RESERVED),
                )
            dropped = self.request(request_id)
            assert dropped is not None
            return dropped

    def retire_attachment(self, request_id: str, *, reason: str) -> None:
        """A manual #for lost its race and the caller closed its unused draft."""
        at = iso(self.now())
        with self._write() as conn:
            req = self.request(request_id)
            if (
                req is None
                or req.state is not S.DRAFTED
                or req.claim_source == "intake"
                or req.has_note
                or req.bead_id is None
            ):
                raise StaleStateError("no unbound attachment")
            check_transition(REQUEST_FLOW, S.DRAFTED, S.DROPPED)
            self._update(
                conn,
                "requests",
                "request_id",
                request_id,
                S.DRAFTED,
                {
                    "state": S.DROPPED,
                    "reason": reason,
                    "withdrawn": 1,
                    "state_since": at,
                    "updated_at": at,
                    "bead_settled": "closed",
                },
            )

    def previous(self, request: Request) -> Request | None:
        """The preceding generation on this anchor, if any."""
        row = self._one(
            "SELECT * FROM requests WHERE anchor = ? AND generation = ?",
            request.anchor,
            request.generation - 1,
        )
        return Request.from_row(row) if row else None

    def generations_up_to(self, request: Request) -> tuple[Request, ...]:
        """``request`` and every earlier generation at its anchor, newest first."""
        rows = self._conn.execute(
            "SELECT * FROM requests WHERE anchor = ? AND generation <= ? "
            "ORDER BY generation DESC",
            (request.anchor, request.generation),
        )
        return tuple(Request.from_row(row) for row in rows)

    def move_requests(self, run: Request, home: AgentRequest) -> bool:
        """File ``run`` and its earlier generations under ``home``, where its task is.

        The caller has proved the move (:mod:`bob_sase.run_home`). Only the address
        changes: a request keeps its identity, generation, state and every fact that a
        gate or a grant compares. Newer generations stay, because they belong to the
        task that has the old address now. A tag there that was handed to one of the
        moved requests is forgotten and has to settle again.

        ``False``, with nothing changed, when ``home`` already has requests.
        """
        if home.block_id is None:
            raise LedgerError("a moved request needs the block ID of its task")
        with self._write() as conn:
            now = self.request(run.request_id)
            if (
                now is None
                or (now.anchor, now.generation) != (run.anchor, run.generation)
                or now.anchor == home.locator
            ):
                raise StaleStateError(f"request {run.request_id} is no longer there")
            if self.current_request(home.locator) is not None:
                return False
            old = (now.anchor, now.generation)
            conn.execute(
                "DELETE FROM observations WHERE locator = ? AND state = ? "
                "AND request_id IN (SELECT request_id FROM requests "
                "WHERE anchor = ? AND generation <= ?)",
                (now.anchor, S.RESERVED, *old),
            )
            conn.execute(
                "UPDATE requests SET anchor = ?, block_id = ?, residence = ? "
                "WHERE anchor = ? AND generation <= ?",
                (home.locator, home.block_id, home.residence, *old),
            )
        return True

    def stage_gate(
        self, request_id: str, *, expect: LedgerState, gate_request_id: str
    ) -> Request:
        """Record a new launch gate for a request, before the gate is created.

        ``claimed -> gated``, or a re-stage of a request already ``gated``
        whose earlier gate closed without effect. Either way the gate count
        rises and the gate is ``pending`` until the bridge sees it close.
        Recording first means a crash before the gate exists leaves a
        ``gated`` request whose gate is missing, which the next tick creates.
        """
        at = iso(self.now())
        with self._write() as conn:
            row = self._one("SELECT * FROM requests WHERE request_id = ?", request_id)
            if row is None:
                raise LedgerError(f"no request {request_id}")
            req = Request.from_row(row)
            if req.state is not expect:
                raise StaleStateError(
                    f"request {request_id} is {req.state}, not {expect}"
                )
            if req.grant_state is not None:
                raise IllegalTransitionError(
                    "a grant-backed request cannot be given a launch gate"
                )
            if expect is S.CLAIMED:
                check_transition(REQUEST_FLOW, req.state, S.GATED)
            elif expect is not S.GATED:
                raise IllegalTransitionError(
                    f"a {expect} request cannot be given a launch gate"
                )
            values: dict[str, Any] = {
                "state": S.GATED,
                "reason": None,
                "gate_request_id": gate_request_id,
                "gates_staged": req.gates_staged + 1,
                "gate_state": "pending",
                "updated_at": at,
            }
            if req.state is not S.GATED:
                values["state_since"] = at
            self._update(conn, "requests", "request_id", request_id, req.state, values)
        found = self.request(request_id)
        assert found is not None
        return found

    def upgrade_mode(
        self, request_id: str, *, expect: LedgerState, to_mode: str
    ) -> Request:
        """Escalate direct work to a plan without changing the reserved identity."""
        with self._write() as conn:
            current = self.request(request_id)
            if current is None or current.state is not expect:
                raise StaleStateError(f"request {request_id} is no longer {expect}")
            if current.mode != "direct" or to_mode != "plan":
                raise IllegalTransitionError("only direct -> plan is allowed")
            self._update(
                conn,
                "requests",
                "request_id",
                request_id,
                expect,
                {"mode": to_mode, "updated_at": iso(self.now())},
            )
            updated = self.request(request_id)
            assert updated is not None
            return updated

    def take_over(
        self,
        request_id: str,
        *,
        worker_agent: str,
        worker_run: str,
        expect: LedgerState = S.FAILED,
    ) -> Request:
        """Give a request to the run that goes on with it, and call it launched.

        The caller has proved that the new run works on the request's bead. A swarm's
        lead changes with the worker. ``first_worker`` keeps the name of the one who had
        the request first.

        ``expect`` is the state the caller saw. A ``launched`` request only changes
        hands. Only this leads from ``declined`` back to ``launched``, and only once the
        card is at work again, which bob refuses when an agent declined the task. Only
        this and :meth:`resume` lead from ``failed`` there.
        """
        agent, run = worker_agent.strip(), worker_run.strip()
        if not agent or not run:
            raise LedgerError("a takeover needs the new worker and its run")
        if expect not in _TAKEN_OVER_FROM:
            raise IllegalTransitionError(f"a {expect} request cannot be taken over")
        with self._write() as conn:
            req = self._current_in(request_id, expect)
            if req.worker_run == run:
                raise IllegalTransitionError(f"run {run} already had the request")
            if expect is not S.FAILED and not req.single_worker:
                raise IllegalTransitionError(f"request {request_id} has a swarm")
            if expect is S.DECLINED and req.note_state not in ACTIVE_AGENT_STATES:
                raise IllegalTransitionError(
                    f"the card of declined request {request_id} is not at work"
                )
            at = iso(self.now())
            first = req.first_worker or req.lead_agent or req.worker_agent
            values: dict[str, object] = {
                "updated_at": at,
                "worker_agent": agent,
                "worker_run": run,
                "lead_agent": (
                    agent
                    if req.mode == "research" or req.swarm is not None
                    else req.lead_agent
                ),
                "first_worker": first or req.bead_id,
            }
            if expect is not S.LAUNCHED:
                values |= {"state": S.LAUNCHED, "reason": None, "state_since": at}
            self._update(conn, "requests", "request_id", request_id, expect, values)
            taken = self.request(request_id)
            assert taken is not None
            return taken

    def correct_coderless(self, request_id: str, *, to: LedgerState) -> Request:
        """Move a declined request to review, for a coder that nobody saw at work.

        This is no ordinary move: a request that an agent declined only leads to
        ``dropped``. The caller has proved that the plan had no coder at first and that
        one has returned the work since. The card has to say so already.
        """
        if to not in (S.REVIEW, S.REVIEW_THIN):
            raise IllegalTransitionError(f"{S.DECLINED} -> {to} is not a legal move")
        with self._write() as conn:
            req = self._current_in(request_id, S.DECLINED)
            if not req.single_worker:
                raise IllegalTransitionError(f"request {request_id} has a swarm")
            if req.note_state != to:
                raise IllegalTransitionError(
                    f"the card of declined request {request_id} does not say {to}"
                )
            at = iso(self.now())
            self._update(
                conn,
                "requests",
                "request_id",
                request_id,
                S.DECLINED,
                {"state": to, "reason": None, "state_since": at, "updated_at": at},
            )
            corrected = self.request(request_id)
            assert corrected is not None
            return corrected

    def resume(self, request_id: str) -> Request:
        """Call a failed request launched again, with the worker it has.

        The caller has proved that its work goes on below the bead: in a member of its
        task swarm, or in its child epic. The bead never changed hands, so no worker
        does either. :meth:`take_over` is for a bead that did.
        """
        with self._write() as conn:
            self._current_in(request_id, S.FAILED)
            at = iso(self.now())
            self._update(
                conn,
                "requests",
                "request_id",
                request_id,
                S.FAILED,
                {
                    "state": S.LAUNCHED,
                    "reason": None,
                    "state_since": at,
                    "updated_at": at,
                },
            )
            resumed = self.request(request_id)
            assert resumed is not None
            return resumed

    def _current_in(self, request_id: str, state: LedgerState) -> Request:
        """The request, if it is in ``state`` and nothing has replaced it."""
        req = self.request(request_id)
        if req is None or req.state is not state:
            raise StaleStateError(f"request {request_id} is no longer {state}")
        current = self.current_request(req.anchor)
        if current is None or current.request_id != request_id:
            raise StaleStateError(f"request {request_id} was replaced")
        return req

    def annotate(
        self, request_id: str, *, expect: LedgerState, **values: object
    ) -> Request:
        """Record follow-through facts on a request still in ``expect``.

        Only :data:`ANNOTATIONS` columns; times are stored as UTC ISO 8601.
        A request that moved on raises :class:`StaleStateError`.
        """
        unknown = sorted(set(values) - ANNOTATIONS)
        if unknown:
            raise LedgerError(f"annotate cannot write {', '.join(unknown)}")
        stored: dict[str, Any] = {
            key: iso(value) if isinstance(value, datetime) else value
            for key, value in values.items()
        }
        stored["updated_at"] = iso(self.now())
        with self._write() as conn:
            self._update(conn, "requests", "request_id", request_id, expect, stored)
        found = self.request(request_id)
        assert found is not None
        return found

    def record_mirror_digest(self, request_id: str, digest: str) -> Request | None:
        """Record the content-bound mirror digest without moving state.

        Called right after a draft or redo generation is recorded, so a
        later re-render on changed bytes mismatches instead of silently
        drifting. Never raises on a ledger that predates the column: the
        writer path migrates before any draft, and a missing column means
        this host's checkout is older than the migration.
        """
        at = iso(self.now())
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE requests SET mirror_digest = ?, updated_at = ? "
                "WHERE request_id = ?",
                (digest, at, request_id),
            )
            if cursor.rowcount != 1:
                return None
        return self.request(request_id)

    def linked_targets(self, request_id: str) -> tuple[LinkedTarget, ...]:
        """The linked tasks this request's bead already has, oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM linked_targets WHERE request_id = ? ORDER BY rowid",
            (request_id,),
        )
        return tuple(
            LinkedTarget(row["locator"], row["bead_id"], row["file"]) for row in rows
        )

    def record_linked_targets(
        self,
        request_id: str,
        targets: Iterable[LinkedTarget],
        *,
        drafted: bool = False,
    ) -> None:
        """Remember linked tasks that this request's bead has now.

        A target already there keeps its file, and its bead unless this names another.
        ``drafted`` marks these as everything the new bead has, even when it is nothing.
        """
        at = iso(self.now())
        with self._write() as conn:
            conn.executemany(
                "INSERT INTO linked_targets "
                "(request_id, locator, bead_id, file, recorded_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (request_id, locator) DO UPDATE "
                "SET bead_id = COALESCE(excluded.bead_id, bead_id), "
                "file = COALESCE(file, excluded.file)",
                [
                    (request_id, item.locator, item.bead_id, item.file, at)
                    for item in targets
                ],
            )
            if drafted:
                conn.execute(
                    "UPDATE requests SET links_recorded = 1 WHERE request_id = ?",
                    (request_id,),
                )

    def move_linked_target(self, request_id: str, old: str, new: str) -> None:
        """Follow a linked task to its new locator."""
        with self._write() as conn:
            conn.execute(
                "UPDATE linked_targets SET locator = ? "
                "WHERE request_id = ? AND locator = ?",
                (new, request_id, old),
            )

    def mark_links_checked(self, request_id: str) -> None:
        """Record that the late check has read this request's task."""
        with self._write() as conn:
            conn.execute(
                "UPDATE requests SET links_checked_at = ? WHERE request_id = ?",
                (iso(self.now()), request_id),
            )

    def live_text(self, request_id: str) -> LiveText:
        """What is known about keeping this request's bead current; blank at first."""
        row = self._one("SELECT * FROM live_texts WHERE request_id = ?", request_id)
        return LiveText(request_id) if row is None else LiveText.from_row(row)

    def live_texts(self) -> tuple[LiveText, ...]:
        rows = self._conn.execute("SELECT * FROM live_texts ORDER BY rowid")
        return tuple(LiveText.from_row(row) for row in rows)

    def save_live_text(self, text: LiveText) -> None:
        values = text.to_row()
        names = ", ".join(values)
        marks = ", ".join(f":{name}" for name in values)
        with self._write() as conn:
            conn.execute(
                f"INSERT OR REPLACE INTO live_texts ({names}) VALUES ({marks})", values
            )

    def live_notes(self, request_id: str) -> tuple[LiveNote, ...]:
        """The notes that told this request's agent of a change, oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM live_notes WHERE request_id = ? ORDER BY rowid",
            (request_id,),
        )
        return tuple(
            LiveNote(
                row["note_id"],
                when(row["sent_at"]),
                done=bool(row["done"]),
                read_at=maybe_when(row["read_at"]),
            )
            for row in rows
        )

    def record_live_notes(
        self, request_id: str, note_ids: Iterable[str], *, done: bool = False
    ) -> None:
        """Remember notes that are on the bead. One already there keeps its time."""
        at = iso(self.now())
        with self._write() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO live_notes (request_id, note_id, sent_at, done) "
                "VALUES (?, ?, ?, ?)",
                [(request_id, note_id, at, int(done)) for note_id in note_ids],
            )

    def record_live_read(self, request_id: str, note_id: str, at: datetime) -> None:
        """Remember when a note had been read. The first time stays."""
        with self._write() as conn:
            conn.execute(
                "UPDATE live_notes SET read_at = ? "
                "WHERE request_id = ? AND note_id = ? AND read_at IS NULL",
                (iso(at), request_id, note_id),
            )

    def live_copies(self, request_id: str) -> tuple[LiveCopy, ...]:
        """The copies of this request's notes on epics, oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM live_copies WHERE request_id = ? ORDER BY rowid",
            (request_id,),
        )
        return tuple(
            LiveCopy(row["note_id"], row["epic_id"], row["copy_id"]) for row in rows
        )

    def record_live_copies(self, request_id: str, copies: Iterable[LiveCopy]) -> None:
        with self._write() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO live_copies "
                "(request_id, note_id, epic_id, copy_id) VALUES (?, ?, ?, ?)",
                [(request_id, c.note_id, c.epic_id, c.copy_id) for c in copies],
            )

    def request(self, request_id: str) -> Request | None:
        row = self._one("SELECT * FROM requests WHERE request_id = ?", request_id)
        return None if row is None else Request.from_row(row)

    def request_for_digest(self, digest12: str) -> Request | None:
        row = self._one("SELECT * FROM requests WHERE digest12 = ?", digest12)
        return None if row is None else Request.from_row(row)

    def requests_for_gate(self, gate_request_id: str) -> tuple[Request, ...]:
        """Every request whose current launch gate is ``gate_request_id``."""
        rows = self._conn.execute(
            "SELECT * FROM requests WHERE gate_request_id = ? "
            "ORDER BY created_at, anchor, generation",
            (gate_request_id,),
        )
        return tuple(Request.from_row(row) for row in rows)

    def request_for_bead(self, bead_id: str) -> Request | None:
        row = self._one("SELECT * FROM requests WHERE bead_id = ?", bead_id)
        return None if row is None else Request.from_row(row)

    def redo_chain(self, request: Request) -> dict[str, str]:
        """Earlier bead IDs and their request refs, back to the last fresh tag.

        A tag can reuse the same anchor and increment the generation too. Only
        Request changes (a redo_change_id) joins a row to its predecessor.
        """
        chain: dict[str, str] = {}
        if request.redo_change_id is None:
            return chain
        rows = self._conn.execute(
            "SELECT * FROM requests WHERE anchor = ? AND generation < ? "
            "ORDER BY generation DESC",
            (request.anchor, request.generation),
        )
        for row in rows:
            prior = Request.from_row(row)
            if prior.destination.key != request.destination.key or not prior.bead_id:
                break
            chain[prior.bead_id] = prior.external_ref
            if prior.redo_change_id is None:
                break
        return chain

    def current_request(self, anchor: str) -> Request | None:
        """The newest generation reserved for an anchored block."""
        row = self._one(
            "SELECT * FROM requests WHERE anchor = ? ORDER BY generation DESC LIMIT 1",
            anchor,
        )
        return None if row is None else Request.from_row(row)

    def claimed_request(
        self, anchor: str, *, before: int | None = None
    ) -> Request | None:
        """Newest generation that might have run, optionally before a given one."""
        rows = self._conn.execute(
            "SELECT * FROM requests WHERE anchor = ? AND (? IS NULL OR generation < ?) "
            "ORDER BY generation DESC",
            (anchor, before, before),
        )
        for row in rows:
            request = Request.from_row(row)
            if not request.never_claimed:
                return request
        return None

    def active_request_for_worker(self, worker_agent: str) -> Request | None:
        return self._active_for("worker_agent", worker_agent)

    def active_request_for_lead(self, lead_agent: str) -> Request | None:
        return self._active_for("lead_agent", lead_agent)

    def _active_for(
        self, column: Literal["worker_agent", "lead_agent"], name: str
    ) -> Request | None:
        rows = self._conn.execute(
            f"SELECT * FROM requests WHERE {column} = ? ORDER BY created_at DESC",
            (name,),
        )
        found = (Request.from_row(row) for row in rows)
        return next((req for req in found if not req.is_terminal), None)

    def requests(self, *states: LedgerState) -> tuple[Request, ...]:
        rows = self._conn.execute(
            "SELECT * FROM requests ORDER BY created_at, anchor, generation"
        )
        found = (Request.from_row(row) for row in rows)
        return tuple(req for req in found if not states or req.state in states)

    def live_requests_matching(
        self, residence: str, intent_digest: str
    ) -> tuple[Request, ...]:
        """Live requests and withdrawals still waiting for a bead close.

        A sync can restore an older copy of a line without its block ID or
        link; such a line **is** the live request it matches.
        """
        rows = self._conn.execute(
            "SELECT * FROM requests WHERE residence = ? AND intent_digest = ? "
            "ORDER BY created_at",
            (residence, intent_digest),
        )
        found = (Request.from_row(row) for row in rows)
        return tuple(req for req in found if not req.is_terminal or req.cleanup_pending)

    # ------------------------------------------------------------------ #
    # Budget, notifications, trips
    # ------------------------------------------------------------------ #

    def get_meta(self, key: str) -> str | None:
        """One ``meta`` value, or ``None`` when the key has never been set."""
        row = self._one("SELECT value FROM meta WHERE key = ?", key)
        return None if row is None else str(row["value"])

    def set_meta(self, key: str, value: str) -> None:
        """Write one ``meta`` row. No schema bump: ``meta`` has been there since v1."""
        with self._write() as conn:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def clear_meta(self, key: str) -> None:
        """Remove one ``meta`` row, if it is there."""
        if self.get_meta(key) is None:
            return
        with self._write() as conn:
            conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    def launch_authority(self) -> str:
        """Which path may launch: ``gate`` or ``approved``; anything else disables."""
        value = self.get_meta(LAUNCH_AUTHORITY_KEY)
        return "gate" if value is None else value

    def launch_decisions_enabled(self) -> bool:
        """Whether the stored authority names a real launch path."""
        return self.launch_authority() in LAUNCH_AUTHORITIES

    def _set_launch_authority(self, value: str) -> None:
        """Commit one authority switch. Internal until the handoff phase.

        Only ``gate`` or ``approved`` may be committed; anything else raises
        so a corrupted authority can never be written by this setter (inject
        one via ``set_meta`` in tests to prove fail-closed reads).
        """
        if value not in LAUNCH_AUTHORITIES:
            raise LedgerError(f"unknown launch authority {value!r}")
        self.set_meta(LAUNCH_AUTHORITY_KEY, value)

    def _finish_launch_rollback(self) -> None:
        """Atomically restore gate authority and clear the rollback fence."""
        with self._write() as conn:
            authority = self.get_meta(LAUNCH_AUTHORITY_KEY)
            rollback = self.get_meta(LAUNCH_ROLLBACK_KEY)
            if authority != "approved" or rollback != "active":
                raise LedgerError("launch rollback is not active")
            conn.execute(
                "UPDATE meta SET value = 'gate' WHERE key = ?",
                (LAUNCH_AUTHORITY_KEY,),
            )
            conn.execute("DELETE FROM meta WHERE key = ?", (LAUNCH_ROLLBACK_KEY,))

    def counts_by_state(self) -> dict[str, int]:
        """How many request rows sit in each ledger state (counts only)."""
        rows = self._conn.execute(
            "SELECT state, COUNT(*) AS n FROM requests GROUP BY state"
        )
        return {str(row["state"]): int(row["n"]) for row in rows}

    def budget_used(self, day: date) -> int:
        """Requests counted on one New York day (a plain count, never a limit)."""
        return self._budget_used(day)

    def _budget_used(self, day: date) -> int:
        row = self._one(
            "SELECT reservations FROM budget WHERE ny_date = ?", day.isoformat()
        )
        return 0 if row is None else int(row["reservations"])

    def claim_notification(self, key: str, *, request_id: str | None = None) -> bool:
        """True the first time ``key`` is claimed: post that notification."""
        with self._write() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO notifications (key, request_id, posted_at) "
                "VALUES (?, ?, ?)",
                (key, request_id, iso(self.now())),
            )
        return cursor.rowcount == 1

    def has_notified(self, key: str) -> bool:
        """Whether ``key`` was claimed, without claiming it."""
        found = self._one("SELECT 1 FROM notifications WHERE key = ?", key)
        return found is not None

    def active_trip(self) -> Trip | None:
        row = self._one(
            "SELECT * FROM trips WHERE cleared_at IS NULL ORDER BY id DESC LIMIT 1"
        )
        return None if row is None else Trip.from_row(row)

    def trip(self, reason: str) -> Trip:
        """Turn intake off; an already-active trip keeps its first reason."""
        if not reason.strip():
            raise LedgerError("a trip needs a reason")
        with self._write() as conn:
            active = self.active_trip()
            if active is not None:
                return active
            conn.execute(
                "INSERT INTO trips (reason, tripped_at) VALUES (?, ?)",
                (reason, iso(self.now())),
            )
        tripped = self.active_trip()
        assert tripped is not None
        return tripped

    def clear_trip(self) -> Trip | None:
        """Clear the active trip; returns it, or ``None`` when none was set."""
        with self._write() as conn:
            active = self.active_trip()
            if active is None:
                return None
            conn.execute(
                "UPDATE trips SET cleared_at = ? WHERE id = ?",
                (iso(self.now()), active.id),
            )
        row = self._one("SELECT * FROM trips WHERE id = ?", active.id)
        assert row is not None
        return Trip.from_row(row)

    # ------------------------------------------------------------------ #
    # Plumbing
    # ------------------------------------------------------------------ #

    @staticmethod
    def _update(
        conn: sqlite3.Connection,
        table: str,
        key_column: str,
        key: object,
        expect: LedgerState,
        values: Mapping[str, Any],
    ) -> None:
        """One compare-and-set ``UPDATE``; a lost race raises."""
        columns = ", ".join(f"{column} = ?" for column in values)
        try:
            cursor = conn.execute(
                f"UPDATE {table} SET {columns} WHERE {key_column} = ? AND state = ?",
                (*values.values(), key, expect),
            )
        except sqlite3.IntegrityError as exc:
            raise LedgerError(f"the ledger refused the {table} update: {exc}") from exc
        if cursor.rowcount != 1:
            raise StaleStateError(f"{table} row {key} is no longer {expect}")


# --------------------------------------------------------------------------- #
# Opening
# --------------------------------------------------------------------------- #


def _is_held(row: sqlite3.Row) -> bool:
    """Whether the tag of this observation was refused, or waits for another task."""
    obs = Observation.from_row(row)
    return obs.state is S.REFUSED or obs.wait_state is not None


@contextmanager
def writer_lock(
    env: Mapping[str, str] | None = None,
    *,
    wait_seconds: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[WriterLock]:
    """Hold the ledger's exclusive writer ``flock``, or raise busy.

    With ``wait_seconds`` it queues for the lock that long: see :class:`WriterLock`.
    """
    lock = WriterLock(env, sleep=sleep)
    lock.take(wait_seconds)
    try:
        yield lock
    finally:
        lock.release()


@contextmanager
def only_run(name: str, env: Mapping[str, str] | None = None) -> Iterator[None]:
    """Be the only running job called ``name``, or raise busy at once.

    A tick lets others write while it runs, so the ledger's own lock does not keep a
    second tick away.
    """
    path = run_lock_path(name, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LedgerBusyError(f"another dispatch {name} is running") from exc
        yield
    finally:
        os.close(fd)


@contextmanager
def open_ledger(
    env: Mapping[str, str] | None = None,
    *,
    clock: Clock | None = None,
    new_request_id: Callable[[], str] | None = None,
    wait_seconds: float = 0.0,
) -> Iterator[Ledger]:
    """Take the writer lock, then open (and migrate) this host's ledger."""
    with writer_lock(env, wait_seconds=wait_seconds) as lock:
        ledger = Ledger.connect(
            ledger_path(env), clock=clock, new_request_id=new_request_id, lock=lock
        )
        try:
            yield ledger
        finally:
            ledger.close()


@contextmanager
def readonly_ledger(
    path: Path, *, clock: Clock | None = None
) -> Iterator[Ledger | None]:
    """The ledger at ``path`` without the writer lock, or ``None`` without a usable one.

    It never creates, migrates, or writes the file.
    """
    conn: sqlite3.Connection | None = None
    try:
        ledger: Ledger | None = None
        with suppress(sqlite3.Error):
            if path.is_file():
                conn = sqlite3.connect(
                    f"file:{path}?mode=ro", uri=True, isolation_level=None
                )
                conn.row_factory = sqlite3.Row
                if schema_version(conn) >= 1:
                    ledger = Ledger(conn, clock=clock)
        yield ledger
    finally:
        if conn is not None:
            conn.close()


@contextmanager
def snapshot_ledger(
    path: Path, *, clock: Clock | None = None
) -> Iterator[Ledger | None]:
    """:func:`readonly_ledger` in the schema of this sase-bob, for reports.

    A ledger with an older one is copied into memory and migrated there. ``None`` means
    that there is no ledger yet; one that cannot be read raises :class:`LedgerError`.
    """
    with readonly_ledger(path, clock=clock) as ledger:
        if ledger is None:
            if path.is_file() and path.stat().st_size:
                raise LedgerError("the dispatch ledger cannot be read")
            yield None
        elif ledger.schema_version == SCHEMA_VERSION:
            yield ledger
        else:
            with closing(sqlite3.connect(":memory:", isolation_level=None)) as copy:
                ledger._conn.backup(copy)
                copy.row_factory = sqlite3.Row
                migrate(copy)
                yield Ledger(copy, clock=clock)


__all__ = [
    "ANNOTATIONS",
    "BUSY_TIMEOUT_SECONDS",
    "CLAIMED_NOTE",
    "LAUNCH_AUTHORITIES",
    "LAUNCH_AUTHORITY_KEY",
    "LOCK_POLL_SECONDS",
    "SYNCHRONOUS_MODES",
    "Clock",
    "DigestCollisionError",
    "Ledger",
    "LedgerBusyError",
    "Synchronous",
    "WriterLock",
    "only_run",
    "open_ledger",
    "readonly_ledger",
    "snapshot_ledger",
    "writer_lock",
]
