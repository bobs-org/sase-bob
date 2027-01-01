"""The dispatch ledger: machine-local, durable state for the ``#agent`` loop.

One sqlite database, ``state_dir()/dispatch.sqlite`` (WAL mode), holds every
fact the bridge must not forget across ticks, crashes, and restarts:

- ``observations``: each ``#agent``-tagged task line intake is working on,
  with its ``intent_digest``, sightings, and intake state;
- ``baseline``: every tag present when dispatch was first enabled;
- ``requests``: one row per request generation, from reserve to terminal;
- ``budget``: New York day (``America/New_York``) -> requests counted;
- ``notifications``: the dedupe key of each failure notification posted;
- ``trips``: the automatic intake kill switch and its reason;
- ``linked_targets``: the linked tasks each bead already has;
- ``live_texts``, ``live_notes`` and ``live_copies``: how far each bead's task text has
  been kept current, the notes that told its agent, and their copies on an epic.

**One writer.** Every writer holds an exclusive ``flock`` on
``state_dir()/dispatch.lock`` (:func:`open_ledger` takes it). A second writer gets
:class:`LedgerBusyError` (``code: busy``), at once or after the wait it asked for. A
long run lends the lock out between two agents (:meth:`Ledger.lent`), and a waiter is
sure to get its turn then (:class:`WriterLock`).

**Compare-and-set.** Every state change names the state it expects and runs
inside one ``BEGIN IMMEDIATE`` transaction: a row that moved on raises
:class:`~bob_sase.ledger_states.StaleStateError`, and a move the state machine
does not allow raises :class:`~bob_sase.ledger_states.IllegalTransitionError`.
A crash between two stages therefore leaves the earlier state, and the next
tick resumes from it.

**Identity.** :meth:`Ledger.reserve` draws a random request ID (UUID4) per
generation. ``digest12`` (12 hex of SHA-256 over that ID) is a lookup key
only, the bead's ``external_ref`` ``bob:req:<digest12>``. A new generation of
an anchored block is created only when the caller names the terminal
generation an explicit re-tag supersedes; every other reappearance belongs to
the current generation, for as long as that generation's task is at the anchor.
``anchor`` is where the task was last found. When another task needs the address,
:meth:`Ledger.move_requests` files the old task's generations under its new one.

The ledger never stores vault text: only locators, block IDs, digests, and
the project identity a request routes to.
"""

from __future__ import annotations

from bob_sase.ledger.rows import (
    CLAIM_SOURCES,
    DB_FILE,
    EXTERNAL_REF_PREFIX,
    LOCK_FILE,
    NEW_YORK,
    TURN_FILE,
    UNSYNCED_SETTLE_SECONDS,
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
    ledger_path,
    lock_path,
    new_york_day,
    request_digest,
    request_fingerprint,
)
from bob_sase.ledger.schema import (
    MIGRATIONS,
    SCHEMA_VERSION,
    LedgerSchemaError,
    migrate,
    schema_version,
)
from bob_sase.ledger.states import (
    OBSERVATION_FLOW,
    OBSERVATION_STATES,
    REQUEST_FLOW,
    REQUEST_STATES,
    TERMINAL_STATES,
    IllegalTransitionError,
    LedgerError,
    LedgerState,
    StaleStateError,
    check_transition,
)
from bob_sase.ledger.store import (
    ANNOTATIONS,
    CLAIMED_NOTE,
    LAUNCH_AUTHORITIES,
    LAUNCH_AUTHORITY_KEY,
    LAUNCH_ROLLBACK_KEY,
    Clock,
    DigestCollisionError,
    Ledger,
    LedgerBusyError,
    WriterLock,
    only_run,
    open_ledger,
    readonly_ledger,
    writer_lock,
)

__all__ = [
    "ANNOTATIONS",
    "CLAIMED_NOTE",
    "CLAIM_SOURCES",
    "DB_FILE",
    "EXTERNAL_REF_PREFIX",
    "LAUNCH_AUTHORITIES",
    "LAUNCH_AUTHORITY_KEY",
    "LAUNCH_ROLLBACK_KEY",
    "LOCK_FILE",
    "MIGRATIONS",
    "NEW_YORK",
    "OBSERVATION_FLOW",
    "OBSERVATION_STATES",
    "REQUEST_FLOW",
    "REQUEST_STATES",
    "SCHEMA_VERSION",
    "TERMINAL_STATES",
    "TURN_FILE",
    "UNSYNCED_SETTLE_SECONDS",
    "BaselineEntry",
    "Clock",
    "DigestCollisionError",
    "IllegalTransitionError",
    "Ledger",
    "LedgerBusyError",
    "LedgerError",
    "LedgerSchemaError",
    "LedgerState",
    "LinkedTarget",
    "LiveCopy",
    "LiveNote",
    "LiveText",
    "Observation",
    "ObservedLine",
    "Request",
    "Reservation",
    "StaleStateError",
    "TaskSwarm",
    "Trip",
    "WriterLock",
    "check_transition",
    "ledger_path",
    "lock_path",
    "migrate",
    "new_york_day",
    "only_run",
    "open_ledger",
    "readonly_ledger",
    "request_digest",
    "request_fingerprint",
    "schema_version",
    "writer_lock",
]
