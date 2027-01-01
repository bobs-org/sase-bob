"""The dispatch ledger's sqlite schema and its migrations.

The schema version lives in sqlite's ``PRAGMA user_version``. :func:`migrate`
applies every migration newer than the database inside one ``BEGIN
IMMEDIATE`` transaction, so a crash mid-migration leaves the old schema. A
database newer than this sase-bob refuses instead of being written by code
that does not know its shape.

Migrations are append-only: never edit a shipped one, add the next version.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import Final

from bob_sase.ledger.states import LedgerError

#: One migration: its version and the statements that reach it. No
#: statement may itself contain a ``;`` (so no triggers).
Migration = tuple[int, tuple[str, ...]]

_V1: Final = (
    """
    CREATE TABLE meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    # One row per request generation, from reserve on.
    """
    CREATE TABLE requests (
        request_id TEXT PRIMARY KEY,
        digest12 TEXT NOT NULL UNIQUE,
        anchor TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (generation >= 1),
        block_id TEXT NOT NULL,
        residence TEXT NOT NULL,
        intent_digest TEXT NOT NULL,
        project_key TEXT NOT NULL,
        project_name TEXT NOT NULL,
        visibility TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        budget_day TEXT NOT NULL,
        state TEXT NOT NULL,
        reason TEXT,
        held_from TEXT,
        held_since TEXT,
        bead_id TEXT UNIQUE,
        gate_request_id TEXT,
        launch_attempts INTEGER NOT NULL DEFAULT 0,
        failure_count INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        state_since TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (anchor, generation)
    )
    """,
    "CREATE INDEX requests_by_state ON requests (state)",
    "CREATE INDEX requests_by_intent ON requests (residence, intent_digest)",
    # One row per tagged task line intake is working on.
    """
    CREATE TABLE observations (
        id INTEGER PRIMARY KEY,
        locator TEXT NOT NULL,
        occurrence INTEGER NOT NULL CHECK (occurrence >= 0),
        residence TEXT NOT NULL,
        intent_digest TEXT NOT NULL,
        state TEXT NOT NULL,
        reason TEXT,
        block_id TEXT,
        request_id TEXT REFERENCES requests (request_id),
        sightings INTEGER NOT NULL CHECK (sightings >= 1),
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        state_since TEXT NOT NULL,
        UNIQUE (locator, occurrence)
    )
    """,
    # Every tag present when dispatch was first enabled.
    """
    CREATE TABLE baseline (
        locator TEXT NOT NULL,
        occurrence INTEGER NOT NULL,
        residence TEXT NOT NULL,
        intent_digest TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (locator, occurrence)
    )
    """,
    # New York date (America/New_York) -> requests counted that day.
    """
    CREATE TABLE budget (
        ny_date TEXT PRIMARY KEY,
        reservations INTEGER NOT NULL CHECK (reservations >= 0)
    )
    """,
    # One row per failure notification already posted (its dedupe key).
    """
    CREATE TABLE notifications (
        key TEXT PRIMARY KEY,
        request_id TEXT,
        posted_at TEXT NOT NULL
    )
    """,
    # The automatic intake kill switch: the active trip has no cleared_at.
    """
    CREATE TABLE trips (
        id INTEGER PRIMARY KEY,
        reason TEXT NOT NULL,
        tripped_at TEXT NOT NULL,
        cleared_at TEXT
    )
    """,
)

#: v2 (the launch gate): what the bridge staged, launched, and wrote outside
#: the ledger, so every follow-through converges after a crash.
_V2: Final = (
    # Launch gates staged for this request; the first is ``bob-launch-<bead>``.
    "ALTER TABLE requests ADD COLUMN gates_staged INTEGER NOT NULL DEFAULT 0",
    # ``pending`` while the bridge may still cancel or repair its gate,
    # ``answered`` once seen answered with members still gated, ``closed``.
    "ALTER TABLE requests ADD COLUMN gate_state TEXT",
    # Set just before ``submit_task_launch_for_project`` is called: a launch
    # may have started. With no acknowledgement it is unproven (harvest).
    "ALTER TABLE requests ADD COLUMN launch_submitted_at TEXT",
    # The acknowledgement: the launch proc and when it was recorded.
    "ALTER TABLE requests ADD COLUMN launch_proc_id TEXT",
    "ALTER TABLE requests ADD COLUMN launch_acked_at TEXT",
    # The agent-note state and reason the bridge last wrote (or the claim
    # wrote); NULL while no note exists.
    "ALTER TABLE requests ADD COLUMN note_state TEXT",
    "ALTER TABLE requests ADD COLUMN note_reason TEXT",
    # What the bridge last did to the bead after the gate: closed, or ready.
    "ALTER TABLE requests ADD COLUMN bead_settled TEXT",
    """
    UPDATE requests SET note_state = 'claimed'
    WHERE state IN ('claimed', 'gated', 'launching', 'launched')
       OR held_from IN ('claimed', 'gated', 'launching')
    """,
    "CREATE INDEX requests_by_gate ON requests (gate_request_id)",
)

#: v3 (the return contract): whether this generation was drafted under
#: ``bob_sase.enforcement.enabled``. In-flight rows stay 0, so they keep
#: epic 2's best-effort Review after the switch flips.
_V3: Final = ("ALTER TABLE requests ADD COLUMN enforced INTEGER NOT NULL DEFAULT 0",)

#: v4 (launch authority): which path may launch a request, plus the grant
#: facts the approved path records. ``meta.launch_authority`` is ``gate``
#: until the handoff phase commits a switch to ``approved``. ``grant_state``
#: and ``granted_at`` stay NULL until the grant phase records a grant.
#: An authority outside ``gate``/``approved`` disables launch decisions.
_V4: Final = (
    "ALTER TABLE requests ADD COLUMN grant_state TEXT",
    "ALTER TABLE requests ADD COLUMN granted_at TEXT",
    "INSERT INTO meta (key, value) VALUES ('launch_authority', 'gate') "
    "ON CONFLICT(key) DO NOTHING",
)

#: v5 (bridge-actions): the redo change request that minted this generation.
#: ``redo_change_id`` is the ``change_request`` UUID from the prior
#: generation's agent note; NULL for generations intake reserved. It makes a
#: redo idempotent across crashes: a second tick with the same change ID
#: reuses the generation that already carries it.
_V5: Final = ("ALTER TABLE requests ADD COLUMN redo_change_id TEXT",)

#: v6 (real-mix modes): per-generation dispatch mode (``direct``, ``plan``,
#: ``research``), bound research lead agent name, sparse progress text, and
#: canonical ``report_artifact`` reference.
_V6: Final = (
    "ALTER TABLE requests ADD COLUMN mode TEXT NOT NULL DEFAULT 'direct'",
    "ALTER TABLE requests ADD COLUMN lead_agent TEXT",
    "ALTER TABLE requests ADD COLUMN note_progress TEXT",
    "ALTER TABLE requests ADD COLUMN report_artifact TEXT",
)

#: v7 (gateway.gate_id): the launch gate's SASE notification ID and the
#: Agent Note ``gate_id`` last written, so skip-write and harvest can
#: publish or clear one pending notification without restaging.
_V7: Final = (
    "ALTER TABLE requests ADD COLUMN gate_notification_id TEXT",
    "ALTER TABLE requests ADD COLUMN note_gate_id TEXT",
)

#: v8: an already running SASE worker can own a generation without a launch.
#: v7 is already in use by the gateway notification fields.
_V8: Final = (
    "ALTER TABLE requests ADD COLUMN worker_agent TEXT",
    "ALTER TABLE requests ADD COLUMN worker_run TEXT",
    "ALTER TABLE requests ADD COLUMN claim_source TEXT NOT NULL DEFAULT 'intake' "
    "CHECK (claim_source IN ('intake', 'macro', 'skill', 'cli'))",
    "CREATE INDEX requests_by_worker ON requests (worker_agent)",
    "CREATE INDEX requests_by_lead ON requests (lead_agent)",
)

#: v9 (plan questions): per-worker retained needs_you evidence for child-epic
#: mapping. JSON object mapping child worker ID (phase or land) to its opaque
#: notification ID (or "" when the question has none). NULL means no retained
#: question. Survives ledger reopen; keyed by child ID so a replacement child
#: never inherits its predecessor's pending ID.
_V9: Final = ("ALTER TABLE requests ADD COLUMN plan_question TEXT",)

#: v11 (mirror digest): the content-bound task-mirror digest recorded at
#: draft and redo time, for future one-way sync comparisons.
_V11: Final = ("ALTER TABLE requests ADD COLUMN mirror_digest TEXT",)

#: v12 (recovered human gate): a revoked approved grant that later passes its
#: live checks returns through an individual Launch/Drop gate.
_V12: Final = ("ALTER TABLE requests ADD COLUMN gate_only INTEGER NOT NULL DEFAULT 0",)

#: v10 (task-owned SASE blocks): retain only the opaque content digest and
#: launch policy facts; raw block text stays on the live vault task/bead.
_V10: Final = (
    "ALTER TABLE requests ADD COLUMN sase_block_digest TEXT",
    "ALTER TABLE requests ADD COLUMN requires_cmdsub_gate INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE requests ADD COLUMN bead_size TEXT",
    "ALTER TABLE requests ADD COLUMN research_linker INTEGER NOT NULL DEFAULT 0",
)

#: v13 (links that arrive after dispatch): what each bead already has for the tasks its
#: own task links to. It holds locators and file names, never a title. A draft sets
#: ``links_recorded``, so a bead drafted before v13 is told apart from one whose task
#: linked to nothing. ``links_checked_at`` is when the late check last read the task.
_V13: Final = (
    """
    CREATE TABLE linked_targets (
        request_id TEXT NOT NULL REFERENCES requests (request_id),
        locator TEXT NOT NULL,
        bead_id TEXT,
        file TEXT,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (request_id, locator)
    )
    """,
    "ALTER TABLE requests ADD COLUMN links_recorded INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE requests ADD COLUMN links_checked_at TEXT",
)

#: v14 (canceled tasks): when the request's task was first seen canceled, until
#: it reads open again.
_V14: Final = ("ALTER TABLE requests ADD COLUMN cancel_seen_at TEXT",)

#: v15 (live updates): how far each bead's task text has been kept current, and the
#: notes that told its agent. Digests, times, and counts only, never vault text.
_V15: Final = (
    """
    CREATE TABLE live_texts (
        request_id TEXT PRIMARY KEY REFERENCES requests (request_id),
        renderer_version INTEGER,
        checked_digest TEXT,
        checked_at TEXT,
        watch_digest TEXT,
        watch_since TEXT,
        unsent_since TEXT,
        writing_digest TEXT,
        updates INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT,
        reason TEXT,
        reason_since TEXT
    )
    """,
    """
    CREATE TABLE live_notes (
        request_id TEXT NOT NULL REFERENCES requests (request_id),
        note_id TEXT NOT NULL,
        sent_at TEXT NOT NULL,
        PRIMARY KEY (request_id, note_id)
    )
    """,
)

#: v16 (live updates that are followed up): when the agent had read a note, which notes
#: say that the task was marked done, their copies on the epic that a plan became, and
#: how each run ended.
_V16: Final = (
    "ALTER TABLE live_notes ADD COLUMN done INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE live_notes ADD COLUMN read_at TEXT",
    """
    CREATE TABLE live_copies (
        request_id TEXT NOT NULL REFERENCES requests (request_id),
        note_id TEXT NOT NULL,
        epic_id TEXT NOT NULL,
        copy_id TEXT NOT NULL,
        PRIMARY KEY (request_id, note_id, epic_id)
    )
    """,
    "ALTER TABLE live_texts ADD COLUMN done_since TEXT",
    "ALTER TABLE live_texts ADD COLUMN block_changed INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE live_texts ADD COLUMN missed INTEGER",
)

#: v17 (quiet heartbeats): what the agent note last got from harvest, so that a tick
#: with no news costs no vault commit. ``note_observed_at`` is the ``observed_at`` last
#: written, and ``note_facts`` the other run facts as JSON (host, model, times, counts),
#: never vault text. ``updated_at`` still moves on every tick that sees the agent.
_V17: Final = (
    "ALTER TABLE requests ADD COLUMN note_observed_at TEXT",
    "ALTER TABLE requests ADD COLUMN note_facts TEXT",
)

#: v18 (how fast a tag starts): when each tag came to this machine, and when SASE
#: admitted the launch. When it was taken and granted is on the request already.
_V18: Final = (
    "ALTER TABLE observations ADD COLUMN arrived_at TEXT",
    "ALTER TABLE requests ADD COLUMN tag_arrived_at TEXT",
    "ALTER TABLE requests ADD COLUMN admitted_at TEXT",
)

#: v19: only an explicit withdrawal can vouch for a drop with no claim.
_V19: Final = ("ALTER TABLE requests ADD COLUMN withdrawn INTEGER NOT NULL DEFAULT 0",)

#: v20 (a new agent finishes a failed run): who worked on the request before the first
#: takeover. NULL while its first worker still has it.
_V20: Final = ("ALTER TABLE requests ADD COLUMN first_worker TEXT",)

#: v21 (task swarms): the swarm a request's block starts, as intake checked it. Its
#: fingerprint, the owner's name without the bead ID, how many agents it has, and
#: whether a person has to say yes to that many. NULL or 0 for any other request.
_V21: Final = (
    "ALTER TABLE requests ADD COLUMN swarm_fingerprint TEXT",
    "ALTER TABLE requests ADD COLUMN swarm_owner TEXT",
    "ALTER TABLE requests ADD COLUMN swarm_agents INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE requests ADD COLUMN swarm_asks INTEGER NOT NULL DEFAULT 0",
)

#: v22 (contributions): what the agent note says about the other agents of the swarm, as
#: a digest, and whether one more write may follow once the last of them has ended.
_V22: Final = (
    "ALTER TABLE requests ADD COLUMN contributions_digest TEXT",
    "ALTER TABLE requests ADD COLUMN contributions_open INTEGER NOT NULL DEFAULT 0",
)

MIGRATIONS: Final[tuple[Migration, ...]] = (
    (1, _V1),
    (2, _V2),
    (3, _V3),
    (4, _V4),
    (5, _V5),
    (6, _V6),
    (7, _V7),
    (8, _V8),
    (9, _V9),
    (10, _V10),
    (11, _V11),
    (12, _V12),
    (13, _V13),
    (14, _V14),
    (15, _V15),
    (16, _V16),
    (17, _V17),
    (18, _V18),
    (19, _V19),
    (20, _V20),
    (21, _V21),
    (22, _V22),
)
SCHEMA_VERSION: Final = MIGRATIONS[-1][0]


class LedgerSchemaError(LedgerError):
    """The ledger's schema is newer than this sase-bob, or a migration failed."""


def schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA user_version").fetchone()
    return int(row[0])


def migrate(
    conn: sqlite3.Connection, migrations: Sequence[Migration] = MIGRATIONS
) -> int:
    """Bring ``conn`` (in autocommit mode) up to the newest migration."""
    latest = migrations[-1][0]
    current = schema_version(conn)
    if current > latest:
        raise LedgerSchemaError(
            f"the dispatch ledger has schema v{current}, newer than this "
            f"sase-bob understands (v{latest})",
            hint="upgrade sase-bob on this host; never downgrade it past a ledger",
        )
    if current == latest:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Re-read under the write lock: another process may have migrated.
        current = schema_version(conn)
        for version, statements in migrations:
            if version <= current:
                continue
            for statement in statements:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {int(version)}")
        conn.execute("COMMIT")
    except sqlite3.Error as exc:
        conn.execute("ROLLBACK")
        raise LedgerSchemaError(
            f"migrating the dispatch ledger failed: {exc}",
            hint="the ledger is unchanged; report this with the sase-bob version",
        ) from exc
    return latest


__all__ = [
    "MIGRATIONS",
    "SCHEMA_VERSION",
    "LedgerSchemaError",
    "Migration",
    "migrate",
    "schema_version",
]
