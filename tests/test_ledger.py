"""The dispatch ledger: schema, writer lock, state machine, budgets, identity."""

from __future__ import annotations

import hashlib
import itertools
import os
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase.journal import state_dir
from bob_sase.ledger import (
    MIGRATIONS,
    OBSERVATION_FLOW,
    REQUEST_FLOW,
    SCHEMA_VERSION,
    DigestCollisionError,
    IllegalTransitionError,
    Ledger,
    LedgerBusyError,
    LedgerError,
    LedgerSchemaError,
    LedgerState,
    LinkedTarget,
    LiveCopy,
    LiveNote,
    LiveText,
    ObservedLine,
    Request,
    StaleStateError,
    check_transition,
    ledger_path,
    lock_path,
    migrate,
    new_york_day,
    only_run,
    open_ledger,
    request_digest,
    request_fingerprint,
    schema_version,
    writer_lock,
)
from bob_sase.ledger.rows import WAITS, merged_facts
from bob_sase.ledger.states import HOLDABLE
from bob_sase.models import AgentRequest
from bob_sase.scan import Destination
from fakes.fake_vault import FakeVault, tagged

S = LedgerState
ROOT = Path(__file__).resolve().parent.parent
DEST = Destination("gh_bobs-org__bob-cli", "bob-cli")
LINE = ObservedLine("bob.md@370b9c67", 0, "bob.md", "aaaaaaaaaaaa")
#: 2026-12-15 12:00 New York (EST).
NOON = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)


class Clock:
    """A settable clock the ledger reads."""

    def __init__(self, now: datetime = NOON) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def _ids() -> Iterator[str]:
    for n in itertools.count(1):
        yield f"00000000-0000-4000-8000-{n:012d}"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def ledger(clock: Clock, tmp_path: Path) -> Iterator[Ledger]:
    ids = _ids()
    opened = Ledger.connect(
        tmp_path / "dispatch.sqlite",
        clock=clock,
        new_request_id=lambda: next(ids),
        synchronous="OFF",  # fsync per commit is slow and proves nothing here
    )
    yield opened
    opened.close()


def _raw(ledger: Ledger) -> sqlite3.Connection:
    conn: sqlite3.Connection = ledger._conn
    return conn


def _anchored(ledger: Ledger, line: ObservedLine = LINE, block: str = "fix") -> int:
    """Observe, settle, and anchor one line; returns its observation id."""
    obs = ledger.observe(line)
    ledger.transition_observation(obs.id, expect=S.OBSERVED, to=S.SETTLED)
    anchored = ledger.transition_observation(
        obs.id,
        expect=S.SETTLED,
        to=S.ANCHORED,
        locator=f"{line.residence}#^{block}",
        block_id=block,
    )
    return anchored.id


def _reserve(ledger: Ledger, observation_id: int, **kwargs: Any) -> Request:
    options: dict[str, Any] = {
        "destination": DEST,
        "visibility": "private",
        "fingerprint": "f" * 16,
    }
    options.update(kwargs)
    return ledger.reserve(observation_id, **options).request


def _reserved(ledger: Ledger, block: str = "fix") -> Request:
    line = ObservedLine(f"bob.md@{block}", 0, "bob.md", f"digest-{block}")
    return _reserve(ledger, _anchored(ledger, line, block))


def _consume_tags(ledger: Ledger, clock: Clock) -> None:
    """A claim consumed every tag: the next tick sees none of them."""
    clock.advance(minutes=1)
    ledger.forget_unseen(clock.now)


def _force(ledger: Ledger, request_id: str, state: LedgerState, **extra: Any) -> None:
    """Put a request straight into ``state`` (test setup only)."""
    bead = f"sase-{request_id[-4:]}"  # one bead per request
    values = {"state": state, "bead_id": bead, "gate_request_id": "g-1", **extra}
    columns = ", ".join(f"{column} = ?" for column in values)
    _raw(ledger).execute(
        f"UPDATE requests SET {columns} WHERE request_id = ?",
        (*values.values(), request_id),
    )


# --------------------------------------------------------------------------- #
# Schema and migrations
# --------------------------------------------------------------------------- #


def test_a_fresh_ledger_is_migrated_and_in_wal_mode(ledger: Ledger) -> None:
    conn = _raw(ledger)
    assert ledger.schema_version == SCHEMA_VERSION == 22
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "observations",
        "baseline",
        "requests",
        "budget",
        "notifications",
        "trips",
        "meta",
    } <= tables


def test_reopening_is_idempotent(clock: Clock, tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    first = Ledger.connect(path, clock=clock)
    first.trip("crash loop")
    first.close()
    again = Ledger.connect(path, clock=clock)
    assert again.schema_version == SCHEMA_VERSION
    trip = again.active_trip()
    assert trip is not None and trip.reason == "crash loop"
    again.close()


def test_a_later_migration_applies_on_top_and_keeps_rows(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    first = Ledger.connect(path)
    first.claim_notification("launch-failed:abc")
    first.close()
    next_version = SCHEMA_VERSION + 1
    extra = (next_version, ("ALTER TABLE trips ADD COLUMN source TEXT",))
    conn = sqlite3.connect(path, isolation_level=None)
    assert migrate(conn, (*MIGRATIONS, extra)) == next_version
    assert schema_version(conn) == next_version
    assert conn.execute("SELECT key FROM notifications").fetchall() == [
        ("launch-failed:abc",)
    ]
    # Already current: nothing to do.
    assert migrate(conn, (*MIGRATIONS, extra)) == next_version
    conn.close()


def test_v2_upgrades_a_v1_ledger_and_marks_claimed_notes(tmp_path: Path) -> None:
    """A v1 ledger gains the launch-gate columns; claimed requests have notes."""
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:1])
    assert schema_version(conn) == 1
    columns = (
        "request_id, digest12, anchor, generation, block_id, residence, "
        "intent_digest, project_key, project_name, visibility, fingerprint, "
        "budget_day, state, held_from, created_at, state_since, updated_at"
    )
    at = "2026-12-15T17:00:00.000000+00:00"
    rows = [
        ("r-claimed", "d1", "a#^1", "claimed", None),
        ("r-drafted", "d2", "a#^2", "drafted", None),
        ("r-held", "d3", "a#^3", "held", "gated"),
        ("r-held-early", "d4", "a#^4", "held", "reserved"),
    ]
    for request_id, digest, anchor, state, held_from in rows:
        conn.execute(
            f"INSERT INTO requests ({columns}) VALUES "
            "(?, ?, ?, 1, 'b', 'n.md', 'i', 'k', 'K', 'private', 'f', "
            "'2026-12-15', ?, ?, ?, ?, ?)",
            (request_id, digest, anchor, state, held_from, at, at, at),
        )
    conn.close()
    ledger = Ledger.connect(path)
    assert ledger.schema_version == SCHEMA_VERSION
    notes = {r.request_id: r.note_state for r in ledger.requests()}
    assert notes == {
        "r-claimed": "claimed",
        "r-drafted": None,
        "r-held": "claimed",
        "r-held-early": None,
    }
    claimed = ledger.request("r-claimed")
    assert claimed is not None
    assert claimed.gates_staged == 0 and claimed.gate_state is None
    assert claimed.launch_submitted_at is None and claimed.bead_settled is None
    assert all(not request.enforced for request in ledger.requests())
    ledger.close()


def test_v3_adds_enforced_defaulting_to_off(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:2])
    assert schema_version(conn) == 2
    names = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert "enforced" not in names
    conn.close()
    ledger = Ledger.connect(path)
    assert ledger.schema_version == SCHEMA_VERSION
    conn = _raw(ledger)
    columns = {row[1]: row[4] for row in conn.execute("PRAGMA table_info(requests)")}
    assert "enforced" in columns
    ledger.close()


def test_v4_seeds_gate_authority_and_nullable_grant_facts(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:3])
    assert schema_version(conn) == 3
    names = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert "grant_state" not in names and "granted_at" not in names
    conn.close()
    ledger = Ledger.connect(path)
    assert ledger.schema_version == SCHEMA_VERSION == 22
    assert ledger.launch_authority() == "gate"
    assert ledger.launch_decisions_enabled()
    conn = _raw(ledger)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert "grant_state" in columns and "granted_at" in columns
    req = _reserved(ledger)
    assert req.grant_state is None and req.granted_at is None
    ledger.close()


def test_v5_adds_redo_change_id_defaulting_to_null(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:4])
    assert schema_version(conn) == 4
    names = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert "redo_change_id" not in names
    conn.close()
    ledger = Ledger.connect(path)
    assert ledger.schema_version == SCHEMA_VERSION == 22
    conn = _raw(ledger)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert "redo_change_id" in columns
    req = _reserved(ledger)
    assert req.redo_change_id is None
    assert ledger.request_for_change("missing") is None
    ledger.close()


def test_v6_migrates_v5_rows_with_default_mode_and_null_research_columns(
    tmp_path: Path,
) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:5])
    assert schema_version(conn) == 5
    names = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert not {"mode", "lead_agent", "note_progress", "report_artifact"} & names
    at = "2026-12-15T17:00:00.000000+00:00"
    conn.execute(
        "INSERT INTO requests (request_id, digest12, anchor, generation, block_id, "
        "residence, intent_digest, project_key, project_name, visibility, "
        "fingerprint, budget_day, state, created_at, state_since, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "req-v5",
            "e" * 12,
            "bob.md#^old",
            1,
            "old",
            "bob.md",
            "intent-v5",
            "gh_bobs-org__bob-cli",
            "bob-cli",
            "private",
            "fp-v5",
            "2026-12-15",
            "claimed",
            at,
            at,
            at,
        ),
    )
    conn.close()

    ledger = Ledger.connect(path)
    assert ledger.schema_version == SCHEMA_VERSION == 22
    migrated = ledger.request("req-v5")
    assert migrated is not None
    assert migrated.mode == "direct"
    assert migrated.lead_agent is None
    assert migrated.note_progress is None
    assert migrated.report_artifact is None
    assert migrated.gate_notification_id is None
    assert migrated.note_gate_id is None
    assert migrated.claim_source == "intake"
    assert migrated.worker_agent is migrated.worker_run is None
    assert migrated.plan_question is None

    # Reserve research mode, annotate v6 columns, and verify redo preserves mode.
    obs = ledger.observe(
        ObservedLine(
            locator="bob.md#^research-task",
            occurrence=0,
            residence="bob.md",
            intent_digest="intent-res",
        )
    )
    ledger.transition_observation(obs.id, expect=S.OBSERVED, to=S.SETTLED)
    ledger.transition_observation(
        obs.id, expect=S.SETTLED, to=S.ANCHORED, block_id="research-task"
    )
    res = ledger.reserve(
        obs.id,
        destination=DEST,
        visibility="private",
        fingerprint="fp-res",
        mode="research",
    )
    assert res.request.mode == "research"
    annotated = ledger.annotate(
        res.request.request_id,
        expect=S.RESERVED,
        lead_agent="research.bob_cli_1.final",
        note_progress="1/2",
        report_artifact="file:explicit:abc123",
    )
    assert annotated.lead_agent == "research.bob_cli_1.final"
    assert annotated.note_progress == "1/2"
    assert annotated.report_artifact == "file:explicit:abc123"

    terminal = ledger.transition(
        annotated.request_id, expect=S.RESERVED, to=S.DROPPED, reason="done"
    )
    redo = ledger.reserve_redo(
        terminal,
        change_id="chg-res-1",
        destination=DEST,
        visibility="private",
        fingerprint="fp-res-2",
    )
    assert redo.created is True
    assert redo.request.mode == "research"
    assert redo.request.generation == 2
    assert redo.request.lead_agent is None
    assert redo.request.report_artifact is None
    ledger.close()


@pytest.mark.parametrize("version", [6, 7])
def test_migrates_intake_rows_preserving_gateway_ids(
    tmp_path: Path, version: int
) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:version])
    assert schema_version(conn) == version
    names = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert not {"worker_agent", "worker_run", "claim_source"} & names
    at = "2026-12-15T17:00:00.000000+00:00"
    conn.execute(
        "INSERT INTO requests (request_id, digest12, anchor, generation, block_id, "
        "residence, intent_digest, project_key, project_name, visibility, "
        "fingerprint, budget_day, state, created_at, state_since, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "req-v6",
            "f" * 12,
            "bob.md#^old",
            1,
            "old",
            "bob.md",
            "intent-v6",
            "gh_bobs-org__bob-cli",
            "bob-cli",
            "private",
            "fp-v6",
            "2026-12-15",
            "claimed",
            at,
            at,
            at,
        ),
    )
    if version == 7:
        conn.execute(
            "UPDATE requests SET gate_notification_id='pending', note_gate_id='last'"
        )
    conn.close()

    ledger = Ledger.connect(path)
    assert ledger.schema_version == SCHEMA_VERSION == 22
    migrated = ledger.request("req-v6")
    assert migrated is not None
    assert migrated.gate_notification_id == ("pending" if version == 7 else None)
    assert migrated.note_gate_id == ("last" if version == 7 else None)
    assert migrated.claim_source == "intake"
    assert migrated.worker_agent is migrated.worker_run is None
    assert migrated.plan_question is None
    annotated = ledger.annotate(
        migrated.request_id,
        expect=S.CLAIMED,
        gate_notification_id="n-bob-launch-bob-cli-1",
        note_gate_id="n-bob-launch-bob-cli-1",
        plan_question='{"bob-cli-1.1.1":"n-phase-1"}',
    )
    assert annotated.gate_notification_id == "n-bob-launch-bob-cli-1"
    assert annotated.note_gate_id == "n-bob-launch-bob-cli-1"
    assert annotated.plan_question == '{"bob-cli-1.1.1":"n-phase-1"}'
    ledger.close()


def test_v9_adds_nullable_plan_question_defaulting_to_null(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:8])
    assert schema_version(conn) == 8
    names = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert "plan_question" not in names
    conn.close()
    ledger = Ledger.connect(path)
    assert ledger.schema_version == SCHEMA_VERSION == 22
    names = {row[1] for row in ledger._conn.execute("PRAGMA table_info(requests)")}
    assert "plan_question" in names
    req = _reserved(ledger)
    assert req.plan_question is None
    annotated = ledger.annotate(
        req.request_id, expect=S.RESERVED, plan_question='{"a.1":"n-a"}'
    )
    assert annotated.plan_question == '{"a.1":"n-a"}'
    cleared = ledger.annotate(
        annotated.request_id, expect=S.RESERVED, plan_question=None
    )
    assert cleared.plan_question is None
    ledger.close()


def test_v10_adds_sase_block_dispatch_facts(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:9])
    assert schema_version(conn) == 9
    names = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert (
        not {
            "sase_block_digest",
            "requires_cmdsub_gate",
            "bead_size",
            "research_linker",
        }
        & names
    )
    conn.close()

    ledger = Ledger.connect(path)
    assert ledger.schema_version == SCHEMA_VERSION == 22
    legacy = _reserved(ledger)
    assert legacy.sase_block_digest is None
    assert legacy.requires_cmdsub_gate is False
    assert legacy.bead_size is None and legacy.effective_size == "medium"
    assert legacy.research_linker is False
    rich = _reserve(
        ledger,
        _anchored(
            ledger,
            ObservedLine("bob.md@block", 0, "bob.md", "block-intent"),
            "block",
        ),
        sase_block_digest="sha256:" + "a" * 64,
        requires_cmdsub_gate=True,
        bead_size="large",
        research_linker=True,
    )
    assert rich.sase_block_digest == "sha256:" + "a" * 64
    assert rich.requires_cmdsub_gate is True
    assert rich.effective_size == "large" and rich.research_linker is True
    assert rich.gate_only is False
    ledger.close()


def test_v11_migrates_gate_only_default(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:11])
    assert schema_version(conn) == 11
    names = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert "gate_only" not in names
    conn.close()

    ledger = Ledger.connect(path)
    assert ledger.schema_version == SCHEMA_VERSION
    assert "gate_only" in {
        row[1] for row in _raw(ledger).execute("PRAGMA table_info(requests)")
    }
    assert _reserved(ledger).gate_only is False
    ledger.close()


def test_v13_leaves_older_beads_without_a_record_of_their_links(
    tmp_path: Path,
) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:12])
    columns = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert not columns & {"links_recorded", "links_checked_at"}
    conn.close()

    ledger = Ledger.connect(path)
    old = _reserved(ledger)
    assert (old.links_recorded, old.links_checked_at) == (False, None)
    assert ledger.linked_targets(old.request_id) == ()
    ledger.close()


def test_v14_starts_with_no_task_seen_canceled(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:13])
    columns = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert "cancel_seen_at" not in columns
    conn.close()

    ledger = Ledger.connect(path)
    old = _reserved(ledger)
    assert old.cancel_seen_at is None
    seen = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    kept = ledger.annotate(old.request_id, expect=old.state, cancel_seen_at=seen)
    assert kept.cancel_seen_at == seen
    again = ledger.annotate(old.request_id, expect=old.state, cancel_seen_at=None)
    assert again.cancel_seen_at is None
    ledger.close()


def test_v15_starts_with_no_live_text(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:14])
    tables = "SELECT name FROM sqlite_master WHERE type = 'table'"
    assert not {"live_texts", "live_notes"} & {row[0] for row in conn.execute(tables)}
    conn.close()

    ledger = Ledger.connect(path)
    old = _reserved(ledger).request_id
    assert ledger.live_text(old) == LiveText(old) and ledger.live_texts() == ()
    assert ledger.live_notes(old) == ()
    ledger.close()


def test_a_live_text_and_its_notes_are_kept(tmp_path: Path) -> None:
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    ledger = Ledger.connect(tmp_path / "dispatch.sqlite", clock=lambda: now)
    rid = _reserved(ledger).request_id
    text = LiveText(
        rid,
        renderer_version=1,
        checked_digest="c",
        checked_at=now,
        watch_digest="w",
        watch_since=now,
        unsent_since=now,
        writing_digest="w",
        updates=2,
        updated_at=now,
        reason="private_note",
        reason_since=now,
        done_since=now,
        block_changed=True,
        missed=1,
    )
    ledger.save_live_text(text)
    assert ledger.live_text(rid) == text and ledger.live_texts() == (text,)
    ledger.save_live_text(replace(text, reason=None, reason_since=None))
    assert ledger.live_text(rid).reason is None

    ledger.record_live_notes(rid, ["n2"])
    first, now = now, now + timedelta(minutes=5)
    ledger.record_live_notes(rid, ["n2", "n1"])
    assert ledger.live_notes(rid) == (LiveNote("n2", first), LiveNote("n1", now))

    ledger.record_live_notes(rid, ["n3"], done=True)
    ledger.record_live_read(rid, "n1", first)
    ledger.record_live_read(rid, "n1", now)
    assert ledger.live_notes(rid) == (
        LiveNote("n2", first),
        LiveNote("n1", now, read_at=first),
        LiveNote("n3", now, done=True),
    )
    copies = (LiveCopy("n2", "e1", "c1"), LiveCopy("n2", "e2", "c2"))
    for _ in range(2):
        ledger.record_live_copies(rid, copies)
    assert ledger.live_copies(rid) == copies
    ledger.close()


def test_v16_keeps_what_v15_knew(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:15])
    at = "2026-12-25T12:00:00.000000+00:00"
    conn.execute(
        "INSERT INTO live_texts (request_id, checked_at) VALUES ('r', ?)", (at,)
    )
    conn.execute(
        "INSERT INTO live_notes (request_id, note_id, sent_at) VALUES ('r', 'n1', ?)",
        (at,),
    )
    conn.close()

    ledger = Ledger.connect(path)
    noon = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    assert ledger.schema_version == SCHEMA_VERSION == 22
    assert ledger.live_text("r") == LiveText("r", checked_at=noon)
    assert ledger.live_notes("r") == (LiveNote("n1", noon),)
    assert ledger.live_copies("r") == ()
    ledger.close()


V22_COLUMNS = ("contributions_digest", "contributions_open")
V21_COLUMNS = ("swarm_fingerprint", "swarm_owner", "swarm_agents", "swarm_asks")


def test_v22_starts_with_no_contributions(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    old = Ledger.connect(path)
    rid = _failed(old).request_id
    conn = _raw(old)
    for column in V22_COLUMNS:
        conn.execute(f"ALTER TABLE requests DROP COLUMN {column}")
    conn.execute("PRAGMA user_version = 21")
    old.close()

    ledger = Ledger.connect(path)
    kept = ledger.request(rid)
    # A run that ended before the upgrade is never looked at again.
    assert kept is not None and not kept.contributions_open
    assert kept.contributions_digest is None
    wrote = ledger.annotate(
        rid, expect=S.FAILED, contributions_digest="a:b", contributions_open=1
    )
    assert wrote.contributions_open and wrote.contributions_digest == "a:b"
    ledger.close()


def test_v21_starts_with_no_swarm(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    old = Ledger.connect(path)
    rid = _failed(old).request_id
    conn = _raw(old)
    for column in (*V21_COLUMNS, *V22_COLUMNS):
        conn.execute(f"ALTER TABLE requests DROP COLUMN {column}")
    conn.execute("PRAGMA user_version = 20")
    old.close()

    ledger = Ledger.connect(path)
    kept = ledger.request(rid)
    assert kept is not None and kept.state is S.FAILED
    assert (kept.swarm, kept.swarm_owner, kept.requires_individual_gate) == (
        None,
        None,
        False,
    )
    ledger.close()


def test_v20_keeps_a_failed_request_with_its_first_worker(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    old = Ledger.connect(path)
    rid = _failed(old).request_id
    conn = _raw(old)
    conn.execute("ALTER TABLE requests DROP COLUMN first_worker")
    for column in (*V21_COLUMNS, *V22_COLUMNS):
        conn.execute(f"ALTER TABLE requests DROP COLUMN {column}")
    conn.execute("PRAGMA user_version = 19")
    old.close()

    ledger = Ledger.connect(path)
    assert ledger.schema_version == SCHEMA_VERSION == 22
    kept = ledger.request(rid)
    assert kept is not None and kept.state is S.FAILED and kept.first_worker is None
    ledger.close()


def test_v17_starts_with_no_run_facts(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:16])
    columns = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert not columns & {"note_observed_at", "note_facts"}
    conn.close()

    ledger = Ledger.connect(path)
    old = _reserved(ledger)
    assert (old.note_observed_at, old.note_facts) == (None, None)
    seen = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    kept = ledger.annotate(
        old.request_id, expect=old.state, note_observed_at=seen, note_facts="{}"
    )
    assert (kept.note_observed_at, kept.note_facts) == (seen, "{}")
    ledger.close()


def test_merged_facts_keeps_what_an_update_omits() -> None:
    seen = {"observed_at": "2026-12-25T12:00:00+00:00"}
    assert merged_facts(None, seen) is None
    known = merged_facts(None, {"model": "opus", "host": "athena", **seen})
    assert known == '{"host": "athena", "model": "opus"}'
    assert merged_facts(known, {"host": None, **seen}) == known
    assert merged_facts(known, {"host": "apollo"}) == (
        '{"host": "apollo", "model": "opus"}'
    )


def test_linked_targets_only_gain_facts(tmp_path: Path) -> None:
    ledger = Ledger.connect(tmp_path / "dispatch.sqlite")
    rid = _reserved(ledger).request_id
    one, two = LinkedTarget("a.md#^one", "sase-1"), LinkedTarget("a.md#^two")
    ledger.record_linked_targets(rid, [one, two], drafted=True)
    found = ledger.request(rid)
    assert found is not None and found.links_recorded
    assert ledger.linked_targets(rid) == (one, two)

    # A row that a later check says less about keeps what it has.
    ledger.record_linked_targets(
        rid,
        [
            LinkedTarget("a.md#^one", file="linked-one.md"),
            LinkedTarget("a.md#^two", "sase-2"),
        ],
    )
    ledger.record_linked_targets(rid, [LinkedTarget("a.md#^one", "sase-3", "new.md")])
    ledger.move_linked_target(rid, "a.md#^two", "done/a_done.md#^two")
    assert ledger.linked_targets(rid) == (
        LinkedTarget("a.md#^one", "sase-3", "linked-one.md"),
        LinkedTarget("done/a_done.md#^two", "sase-2"),
    )
    assert ledger.linked_targets("somebody-else") == ()
    ledger.close()


def test_a_bead_without_links_is_still_recorded(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)
    ledger = Ledger.connect(tmp_path / "dispatch.sqlite", clock=lambda: now)
    before = _reserved(ledger)
    now += timedelta(hours=1)
    ledger.record_linked_targets(before.request_id, (), drafted=True)
    ledger.mark_links_checked(before.request_id)
    after = ledger.request(before.request_id)
    assert after is not None and after.links_recorded
    assert after.links_checked_at == now
    # Neither is a step of the request itself.
    assert (after.state, after.updated_at) == (before.state, before.updated_at)
    ledger.close()


def test_v4_preserves_populated_v3_rows_and_authority(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:3])
    at = "2026-12-15T17:00:00.000000+00:00"
    conn.execute(
        "INSERT INTO requests (request_id, digest12, anchor, generation, block_id, "
        "residence, intent_digest, project_key, project_name, visibility, "
        "fingerprint, budget_day, state, created_at, state_since, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "req-v3",
            "d" * 12,
            "bob.md#^fix",
            1,
            "fix",
            "bob.md",
            "i" * 12,
            "k",
            "K",
            "private",
            "f" * 16,
            "2026-12-15",
            "claimed",
            at,
            at,
            at,
        ),
    )
    conn.execute("INSERT INTO meta (key, value) VALUES ('launch_authority', 'gate')")
    conn.close()
    ledger = Ledger.connect(path)
    assert ledger.launch_authority() == "gate"
    found = ledger.request("req-v3")
    assert found is not None and found.grant_state is None
    ledger.close()


def test_reopening_keeps_authority_and_grant_facts(
    clock: Clock, tmp_path: Path
) -> None:
    path = tmp_path / "dispatch.sqlite"
    first = Ledger.connect(path, clock=clock)
    assert first.launch_authority() == "gate"
    first._set_launch_authority("approved")
    req = _reserved(first)
    first.annotate(req.request_id, expect=req.state, grant_state="granted")
    first.close()
    again = Ledger.connect(path, clock=clock)
    assert again.launch_authority() == "approved"
    found = again.request(req.request_id)
    assert found is not None and found.grant_state == "granted"
    again.close()


def test_invalid_authority_disables_launch_decisions(ledger: Ledger) -> None:
    assert ledger.launch_decisions_enabled()
    ledger.set_meta("launch_authority", "bogus")
    assert ledger.launch_authority() == "bogus"
    assert not ledger.launch_decisions_enabled()
    with pytest.raises(LedgerError, match="unknown launch authority"):
        ledger._set_launch_authority("bogus")


def test_grant_annotations_are_compare_and_set(ledger: Ledger) -> None:
    req = _reserved(ledger)
    at = ledger.now()
    moved = ledger.annotate(req.request_id, expect=req.state, grant_state="granted")
    assert moved.grant_state == "granted"
    with pytest.raises(StaleStateError):
        ledger.annotate(req.request_id, expect=S.GATED, grant_state="revoked")
    timed = ledger.annotate(
        req.request_id, expect=req.state, granted_at=at, grant_state="granted"
    )
    assert timed.granted_at == at
    with pytest.raises(LedgerError, match="annotate cannot write"):
        ledger.annotate(req.request_id, expect=req.state, state="claimed")  # type: ignore[arg-type]


def test_a_failed_v4_migration_leaves_v3_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:3])
    conn.close()
    broken = (4, ("ALTER TABLE requests ADD COLUMN grant_state TEXT", "NOPE"))
    conn = sqlite3.connect(path, isolation_level=None)
    with pytest.raises(LedgerSchemaError, match="migrating the dispatch ledger"):
        migrate(conn, (*MIGRATIONS[:3], broken))
    assert schema_version(conn) == 3
    names = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert "grant_state" not in names
    conn.close()


def test_a_newer_ledger_refuses(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    Ledger.connect(path).close()
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(
        LedgerSchemaError, match=f"schema v{SCHEMA_VERSION + 1}, newer than"
    ):
        Ledger.connect(path)


def test_a_failed_migration_leaves_the_old_schema(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    Ledger.connect(path).close()
    broken = (SCHEMA_VERSION + 1, ("CREATE TABLE extra (x TEXT)", "THIS IS NOT SQL"))
    conn = sqlite3.connect(path, isolation_level=None)
    with pytest.raises(LedgerSchemaError, match="migrating the dispatch ledger"):
        migrate(conn, (*MIGRATIONS, broken))
    assert schema_version(conn) == SCHEMA_VERSION
    names = conn.execute("SELECT name FROM sqlite_master WHERE name = 'extra'")
    assert names.fetchall() == []
    conn.close()


def test_naive_times_are_refused(tmp_path: Path) -> None:
    ledger = Ledger.connect(
        tmp_path / "dispatch.sqlite", clock=lambda: datetime(2026, 12, 15)
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        ledger.observe(LINE)
    ledger.close()


def test_an_unknown_stored_state_is_a_ledger_error(ledger: Ledger) -> None:
    obs = ledger.observe(LINE)
    _raw(ledger).execute("UPDATE observations SET state = 'confused'")
    with pytest.raises(LedgerError, match="unknown state 'confused'"):
        ledger.observation(obs.id)


# --------------------------------------------------------------------------- #
# The writer lock
# --------------------------------------------------------------------------- #


def test_open_ledger_lives_in_the_state_dir() -> None:
    with open_ledger() as ledger:
        assert ledger.schema_version == SCHEMA_VERSION
    assert ledger_path() == state_dir() / "dispatch.sqlite"
    assert lock_path() == state_dir() / "dispatch.lock"
    assert ledger_path().is_file() and lock_path().is_file()


def test_a_second_writer_in_this_process_is_busy() -> None:
    with open_ledger(), pytest.raises(LedgerBusyError) as excinfo, open_ledger():
        pass  # pragma: no cover - never reached
    assert excinfo.value.code == "busy"
    # Released on exit: the next writer gets in.
    with open_ledger() as ledger:
        assert ledger.schema_version == SCHEMA_VERSION


def test_a_concurrent_second_process_gets_busy(tmp_path: Path) -> None:
    home = tmp_path / "sase-home"
    env = {"SASE_HOME": str(home)}
    holder = (
        "import sys\n"
        "from bob_sase.ledger import writer_lock\n"
        "with writer_lock({'SASE_HOME': sys.argv[1]}):\n"
        "    print('locked', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder, str(home)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        assert proc.stdout.readline().strip() == "locked"
        busy = pytest.raises(LedgerBusyError, match="holds the dispatch ledger lock")
        with busy, open_ledger(env):
            pass  # pragma: no cover - never reached
        proc.stdin.write("\n")
        proc.stdin.flush()
        assert proc.wait(timeout=30) == 0
    finally:
        proc.kill()
    with open_ledger(env) as ledger:
        assert ledger.schema_version == SCHEMA_VERSION


def test_undoing_a_tests_patches_stays_in_the_sandbox(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The real ledger is one ``monkeypatch.undo()`` away otherwise."""
    monkeypatch.setenv("BOB_SASE_TEST", "1")
    monkeypatch.undo()
    assert ledger_path().is_relative_to(tmp_path_factory.getbasetemp())


def test_the_lock_alone_does_not_create_a_ledger(tmp_path: Path) -> None:
    env = {"SASE_HOME": str(tmp_path / "home")}
    with writer_lock(env) as lock:
        assert lock.path == lock_path(env)
    assert not ledger_path(env).exists()


# --------------------------------------------------------------------------- #
# Observations and settling
# --------------------------------------------------------------------------- #


def test_observe_counts_sightings_and_settles(ledger: Ledger, clock: Clock) -> None:
    first = ledger.observe(LINE)
    assert (first.state, first.sightings) == (S.OBSERVED, 1)
    assert not first.is_confirmed(60, NOON)
    clock.advance(seconds=30)
    assert not ledger.observe(LINE).is_confirmed(60, NOON)  # too close together
    clock.advance(seconds=30)
    second = ledger.observe(LINE)
    assert second.sightings == 3
    assert second.is_confirmed(60, NOON)
    assert second.first_seen == NOON
    assert ledger.observation_at(LINE.locator, LINE.occurrence) == second
    # Two sightings are needed even with no settle time at all.
    assert not first.is_confirmed(0, NOON)


def test_a_tag_counts_only_after_a_sync_that_began_after_its_first_sighting(
    ledger: Ledger, clock: Clock
) -> None:
    ledger.observe(LINE)
    clock.advance(seconds=10)
    second = ledger.observe(LINE)
    assert not second.is_confirmed(10, NOON - timedelta(seconds=1))
    assert second.is_confirmed(10, NOON)
    assert not second.is_confirmed(11, NOON)


def test_without_a_sync_time_the_sightings_are_a_minute_apart(
    ledger: Ledger, clock: Clock
) -> None:
    ledger.observe(LINE)
    clock.advance(seconds=59)
    assert not ledger.observe(LINE).is_confirmed(10, None)
    clock.advance(seconds=1)
    minute = ledger.observe(LINE)
    assert minute.is_confirmed(10, None)
    assert not minute.is_confirmed(61, None)


def test_new_intent_restarts_the_settle_clock(ledger: Ledger, clock: Clock) -> None:
    obs = ledger.observe(LINE)
    ledger.transition_observation(obs.id, expect=S.OBSERVED, to=S.SETTLED)
    clock.advance(minutes=5)
    edited = ledger.observe(
        ObservedLine(LINE.locator, 0, LINE.residence, "bbbbbbbbbbbb")
    )
    assert (edited.state, edited.sightings) == (S.OBSERVED, 1)
    assert edited.first_seen == clock.now
    assert edited.intent_digest == "bbbbbbbbbbbb"


def test_twins_are_separate_observations(ledger: Ledger) -> None:
    one = ledger.observe(LINE)
    two = ledger.observe(ObservedLine(LINE.locator, 1, LINE.residence, "a" * 12))
    assert one.id != two.id
    assert [obs.occurrence for obs in ledger.observations()] == [0, 1]
    assert ledger.observations(S.SETTLED) == ()


def test_anchoring_rekeys_the_observation(ledger: Ledger) -> None:
    obs_id = _anchored(ledger)
    anchored = ledger.observation(obs_id)
    assert anchored is not None
    assert (anchored.locator, anchored.block_id) == ("bob.md#^fix", "fix")
    # The next tick sees the anchored locator and finds the same row.
    again = ledger.observe(ObservedLine("bob.md#^fix", 0, "bob.md", LINE.intent_digest))
    assert (again.id, again.state) == (obs_id, S.ANCHORED)
    assert ledger.observation_at(LINE.locator, 0) is None


def test_anchoring_needs_a_block_id(ledger: Ledger) -> None:
    obs = ledger.observe(LINE)
    ledger.transition_observation(obs.id, expect=S.OBSERVED, to=S.SETTLED)
    with pytest.raises(IllegalTransitionError, match="needs the block ID"):
        ledger.transition_observation(obs.id, expect=S.SETTLED, to=S.ANCHORED)


def test_anchoring_onto_a_taken_locator_refuses(ledger: Ledger) -> None:
    ledger.observe(ObservedLine("bob.md#^fix", 0, "bob.md", "c" * 12))
    obs = ledger.observe(LINE)
    ledger.transition_observation(obs.id, expect=S.OBSERVED, to=S.SETTLED)
    with pytest.raises(LedgerError, match="refused the observations update"):
        ledger.transition_observation(
            obs.id,
            expect=S.SETTLED,
            to=S.ANCHORED,
            locator="bob.md#^fix",
            block_id="fix",
        )
    stays = ledger.observation(obs.id)
    assert stays is not None and stays.state is S.SETTLED


def test_refusals_carry_a_reason_and_can_be_rewritten(
    ledger: Ledger, clock: Clock
) -> None:
    obs = ledger.observe(LINE)
    ledger.transition_observation(obs.id, expect=S.OBSERVED, to=S.SETTLED)
    with pytest.raises(IllegalTransitionError, match="refused needs a reason"):
        ledger.transition_observation(obs.id, expect=S.SETTLED, to=S.REFUSED)
    refused = ledger.transition_observation(
        obs.id, expect=S.SETTLED, to=S.REFUSED, reason="not_dispatchable"
    )
    since = refused.state_since
    clock.advance(minutes=1)
    rewritten = ledger.transition_observation(
        obs.id, expect=S.REFUSED, to=S.REFUSED, reason="daily_cap"
    )
    assert (rewritten.reason, rewritten.state_since) == ("daily_cap", since)


def test_back_to_observed_resettles(ledger: Ledger, clock: Clock) -> None:
    obs_id = _anchored(ledger)
    clock.advance(minutes=2)
    back = ledger.transition_observation(obs_id, expect=S.ANCHORED, to=S.OBSERVED)
    assert (back.state, back.sightings, back.first_seen) == (S.OBSERVED, 1, clock.now)


def test_observation_compare_and_set(ledger: Ledger) -> None:
    obs = ledger.observe(LINE)
    with pytest.raises(StaleStateError, match="is observed, not settled"):
        ledger.transition_observation(obs.id, expect=S.SETTLED, to=S.ANCHORED)
    with pytest.raises(IllegalTransitionError, match="only reserve"):
        ledger.transition_observation(obs.id, expect=S.ANCHORED, to=S.RESERVED)
    with pytest.raises(LedgerError, match="no observation 99"):
        ledger.transition_observation(99, expect=S.OBSERVED, to=S.SETTLED)


@pytest.mark.parametrize("current", sorted(OBSERVATION_FLOW))
def test_every_observation_move(ledger: Ledger, current: LedgerState) -> None:
    """Every target from ``current``: legal moves land, the rest raise."""
    for n, target in enumerate(LedgerState):
        obs = ledger.observe(ObservedLine(f"n.md@{n}", 0, "n.md", "a" * 12))
        _raw(ledger).execute(
            "UPDATE observations SET state = ?, block_id = 'fix' WHERE id = ?",
            (current, obs.id),
        )
        move = {"expect": current, "to": target, "reason": "why"}
        # Only reserve() reaches reserved, even from anchored.
        if target in OBSERVATION_FLOW[current] and S.RESERVED not in (target, current):
            moved = ledger.transition_observation(obs.id, **move)
            assert moved.state is target
        else:
            with pytest.raises(IllegalTransitionError):
                ledger.transition_observation(obs.id, **move)
            stays = ledger.observation(obs.id)
            assert stays is not None and stays.state is current


def test_a_reserved_observation_never_moves(ledger: Ledger) -> None:
    obs_id = _anchored(ledger)
    _reserve(ledger, obs_id)
    for target in LedgerState:
        with pytest.raises(IllegalTransitionError):
            ledger.transition_observation(
                obs_id, expect=S.RESERVED, to=target, reason="why"
            )


def test_a_reserved_line_records_new_intent_but_keeps_its_request(
    ledger: Ledger,
) -> None:
    obs_id = _anchored(ledger)
    request = _reserve(ledger, obs_id)
    edited = ledger.observe(ObservedLine("bob.md#^fix", 0, "bob.md", "e" * 12))
    assert (edited.id, edited.state) == (obs_id, S.RESERVED)
    assert edited.request_id == request.request_id
    assert edited.intent_digest != request.intent_digest  # the caller holds it


def test_forget_unseen_drops_lines_whose_tag_is_gone(
    ledger: Ledger, clock: Clock
) -> None:
    gone = ledger.observe(LINE)
    clock.advance(minutes=1)
    tick = clock.now
    kept = ledger.observe(ObservedLine("bob.md@other", 0, "bob.md", "d" * 12))
    forgotten = ledger.forget_unseen(tick)
    assert [obs.id for obs in forgotten] == [gone.id]
    assert [obs.id for obs in ledger.observations()] == [kept.id]


# --------------------------------------------------------------------------- #
# First-enable baseline
# --------------------------------------------------------------------------- #


def test_the_baseline_is_taken_once(ledger: Ledger, clock: Clock) -> None:
    assert ledger.baseline_taken_at() is None
    twin = ObservedLine(LINE.locator, 1, LINE.residence, LINE.intent_digest)
    assert ledger.take_baseline([LINE, twin]) is True
    assert ledger.baseline_taken_at() == NOON
    assert [(e.locator, e.occurrence) for e in ledger.baseline()] == [
        (LINE.locator, 0),
        (LINE.locator, 1),
    ]
    clock.advance(minutes=1)
    assert ledger.take_baseline([ObservedLine("x.md@1", 0, "x.md", "f" * 12)]) is False
    assert len(ledger.baseline()) == 2
    assert ledger.drop_baseline([(LINE.locator, 1), ("missing", 0)]) == 1
    assert [(e.locator, e.occurrence) for e in ledger.baseline()] == [(LINE.locator, 0)]


def test_an_empty_baseline_still_counts_as_taken(ledger: Ledger) -> None:
    assert ledger.take_baseline([]) is True
    assert ledger.baseline_taken_at() == NOON
    assert ledger.baseline() == ()


# --------------------------------------------------------------------------- #
# Reserve: identity, generations, budget
# --------------------------------------------------------------------------- #


def test_reserve_draws_an_id_and_debits_today(ledger: Ledger) -> None:
    obs_id = _anchored(ledger)
    reservation = ledger.reserve(
        obs_id,
        destination=DEST,
        visibility="private",
        fingerprint="f" * 16,
    )
    request = reservation.request
    assert reservation.created
    assert request.request_id == "00000000-0000-4000-8000-000000000001"
    assert (
        request.digest12
        == (hashlib.sha256(request.request_id.encode()).hexdigest()[:12])
    )
    assert request.external_ref == f"bob:req:{request.digest12}"
    assert request.digest_ok
    assert (request.generation, request.state) == (1, S.RESERVED)
    assert (request.anchor, request.block_id) == ("bob.md#^fix", "fix")
    assert (request.destination, request.visibility) == (DEST, "private")
    assert request.budget_day == date(2026, 12, 15)
    assert ledger.budget_used(date(2026, 12, 15)) == 1
    obs = ledger.observation(obs_id)
    assert obs is not None
    assert (obs.state, obs.request_id) == (S.RESERVED, request.request_id)


def test_replaying_a_reserve_never_debits_twice(ledger: Ledger) -> None:
    obs_id = _anchored(ledger)
    first = _reserve(ledger, obs_id)
    again = ledger.reserve(
        obs_id, destination=DEST, visibility="private", fingerprint="x"
    )
    assert not again.created
    assert again.request == first
    assert ledger.budget_used(date(2026, 12, 15)) == 1
    assert len(ledger.requests()) == 1


def test_any_other_reappearance_belongs_to_the_current_generation(
    ledger: Ledger, clock: Clock
) -> None:
    first = _reserve(ledger, _anchored(ledger))
    _consume_tags(ledger, clock)
    # A sync restores the tag on the same anchored line.
    copy = ObservedLine("bob.md@restored", 0, "bob.md", LINE.intent_digest)
    obs_id = _anchored(ledger, copy, block="fix")
    reservation = ledger.reserve(
        obs_id, destination=DEST, visibility="private", fingerprint="x"
    )
    assert not reservation.created
    assert reservation.request.request_id == first.request_id
    assert ledger.budget_used(date(2026, 12, 15)) == 1


def test_a_terminal_generation_without_a_retag_is_not_renewed(
    ledger: Ledger, clock: Clock
) -> None:
    first = _reserve(ledger, _anchored(ledger))
    _force(ledger, first.request_id, S.REVIEW)
    _consume_tags(ledger, clock)
    copy = ObservedLine("bob.md@again", 0, "bob.md", LINE.intent_digest)
    reservation = ledger.reserve(
        _anchored(ledger, copy, block="fix"),
        destination=DEST,
        visibility="private",
        fingerprint="x",
    )
    assert not reservation.created
    assert reservation.request.state is S.REVIEW  # the caller refuses or holds


def test_an_explicit_retag_of_a_terminal_generation_starts_the_next(
    ledger: Ledger, clock: Clock
) -> None:
    first = _reserve(ledger, _anchored(ledger))
    _force(ledger, first.request_id, S.DECLINED)
    _consume_tags(ledger, clock)
    copy = ObservedLine("bob.md@retag", 0, "bob.md", "9" * 12)
    second = _reserve(
        ledger, _anchored(ledger, copy, block="fix"), supersedes=first.request_id
    )
    assert second.generation == 2
    assert second.request_id != first.request_id
    assert second.digest12 != first.digest12
    current = ledger.current_request("bob.md#^fix")
    assert current is not None and current.request_id == second.request_id
    assert ledger.budget_used(date(2026, 12, 15)) == 2


def test_supersedes_must_name_a_terminal_current_generation(
    ledger: Ledger, clock: Clock
) -> None:
    first = _reserve(ledger, _anchored(ledger))
    _consume_tags(ledger, clock)
    copy = ObservedLine("bob.md@retag", 0, "bob.md", "9" * 12)
    obs_id = _anchored(ledger, copy, block="fix")
    with pytest.raises(IllegalTransitionError, match="still reserved"):
        _reserve(ledger, obs_id, supersedes=first.request_id)
    with pytest.raises(StaleStateError, match="not the current generation"):
        _reserve(ledger, obs_id, supersedes="someone-else")
    fresh = _anchored(ledger, ObservedLine("n.md@1", 0, "n.md", "1" * 12), "new")
    with pytest.raises(StaleStateError, match="not the current generation"):
        _reserve(ledger, fresh, supersedes=first.request_id)


def test_reserve_needs_an_anchored_observation(ledger: Ledger) -> None:
    obs = ledger.observe(LINE)
    with pytest.raises(StaleStateError, match="is observed, not anchored"):
        _reserve(ledger, obs.id)
    with pytest.raises(LedgerError, match="no observation 42"):
        _reserve(ledger, 42)


def test_the_days_count_never_refuses_a_reserve(ledger: Ledger) -> None:
    for n in range(1, 16):
        line = ObservedLine(f"n.md@{n}", 0, "n.md", f"digest-{n}")
        _reserve(ledger, _anchored(ledger, line, f"task-{n}"))
        assert ledger.budget_used(date(2026, 12, 15)) == n
    assert len(ledger.requests()) == 15


def test_a_digest_collision_refuses_without_writing(tmp_path: Path) -> None:
    ledger = Ledger.connect(
        tmp_path / "dispatch.sqlite",
        clock=Clock(),
        new_request_id=lambda: "same-id-every-time",
        synchronous="OFF",
    )
    first = _reserve(ledger, _anchored(ledger))
    second = _anchored(ledger, ObservedLine("n.md@1", 0, "n.md", "1" * 12), "two")
    with pytest.raises(DigestCollisionError, match=first.digest12):
        _reserve(ledger, second)
    obs = ledger.observation(second)
    assert obs is not None and obs.state is S.ANCHORED
    assert ledger.budget_used(date(2026, 12, 15)) == 1
    ledger.close()


def test_a_tampered_digest_is_detectable(ledger: Ledger) -> None:
    request = _reserved(ledger)
    _raw(ledger).execute("UPDATE requests SET digest12 = '000000000000'")
    stored = ledger.request(request.request_id)
    assert stored is not None and not stored.digest_ok
    assert ledger.request_for_digest("000000000000") == stored
    assert ledger.request_for_digest(request.digest12) is None


# --------------------------------------------------------------------------- #
# New York days
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("utc", "day"),
    [
        # Winter (EST, UTC-5): midnight is 05:00 UTC.
        (datetime(2026, 12, 16, 4, 59, tzinfo=UTC), date(2026, 12, 15)),
        (datetime(2026, 12, 16, 5, 0, tzinfo=UTC), date(2026, 12, 16)),
        # Summer (EDT, UTC-4): midnight is 04:00 UTC.
        (datetime(2026, 7, 1, 3, 59, tzinfo=UTC), date(2026, 6, 30)),
        (datetime(2026, 7, 1, 4, 0, tzinfo=UTC), date(2026, 7, 1)),
        # Spring forward (2026-03-08): the day still starts at local midnight.
        (datetime(2026, 3, 8, 4, 59, tzinfo=UTC), date(2026, 3, 7)),
        (datetime(2026, 3, 8, 5, 0, tzinfo=UTC), date(2026, 3, 8)),
        (datetime(2026, 3, 9, 3, 59, tzinfo=UTC), date(2026, 3, 8)),
        (datetime(2026, 3, 9, 4, 0, tzinfo=UTC), date(2026, 3, 9)),
        # Fall back (2026-11-01): a 25-hour day.
        (datetime(2026, 11, 1, 3, 59, tzinfo=UTC), date(2026, 10, 31)),
        (datetime(2026, 11, 1, 4, 0, tzinfo=UTC), date(2026, 11, 1)),
        (datetime(2026, 11, 2, 4, 59, tzinfo=UTC), date(2026, 11, 1)),
        (datetime(2026, 11, 2, 5, 0, tzinfo=UTC), date(2026, 11, 2)),
    ],
)
def test_new_york_day(utc: datetime, day: date) -> None:
    assert new_york_day(utc) == day


def test_the_count_rolls_at_new_york_midnight_across_a_restart(
    tmp_path: Path,
) -> None:
    path = tmp_path / "dispatch.sqlite"
    ids = _ids()
    # 23:30 EST on Nov 1, the 25-hour fall-back day; UTC is already Nov 2.
    clock = Clock(datetime(2026, 11, 2, 4, 30, tzinfo=UTC))
    ledger = Ledger.connect(
        path, clock=clock, new_request_id=lambda: next(ids), synchronous="OFF"
    )
    first = _reserve(ledger, _anchored(ledger))
    assert first.budget_day == date(2026, 11, 1)
    late = _anchored(ledger, ObservedLine("n.md@1", 0, "n.md", "1" * 12), "two")
    ledger.close()

    # The host restarts after New York midnight.
    clock.advance(minutes=45)
    ledger = Ledger.connect(
        path, clock=clock, new_request_id=lambda: next(ids), synchronous="OFF"
    )
    # Replaying the first reserve never counts for the new day...
    replay = ledger.reserve(
        _first_observation(ledger),
        destination=DEST,
        visibility="private",
        fingerprint="x",
    )
    assert not replay.created
    assert replay.request.budget_day == date(2026, 11, 1)
    assert ledger.budget_used(date(2026, 11, 2)) == 0
    # ...and a line reserved after midnight does.
    second = _reserve(ledger, late)
    assert second.budget_day == date(2026, 11, 2)
    assert ledger.budget_used(date(2026, 11, 1)) == 1
    assert ledger.budget_used(date(2026, 11, 2)) == 1
    ledger.close()


def _first_observation(ledger: Ledger) -> int:
    return ledger.observations(S.RESERVED)[0].id


# --------------------------------------------------------------------------- #
# Request transitions
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("current", sorted(REQUEST_FLOW))
def test_every_request_move(ledger: Ledger, current: LedgerState) -> None:
    """Every target from ``current``: legal moves land, the rest raise."""
    for target in LedgerState:
        request = _reserved(ledger, f"{current}-{target}")
        held_from = target if target in HOLDABLE else S.GATED
        _force(
            ledger,
            request.request_id,
            current,
            held_from=held_from if current is S.HELD else None,
        )
        move = {"expect": current, "to": target, "reason": "why"}
        if target in REQUEST_FLOW[current]:
            moved = ledger.transition(request.request_id, **move)
            assert moved.state is target
        else:
            with pytest.raises(IllegalTransitionError):
                ledger.transition(request.request_id, **move)
            stays = ledger.request(request.request_id)
            assert stays is not None and stays.state is current


def test_terminal_states_never_move() -> None:
    # Card reactions move reviewed generations to another terminal state;
    # only the final sinks never move.
    assert REQUEST_FLOW[S.DROPPED] == frozenset()
    assert REQUEST_FLOW[S.ACCEPTED] == frozenset()
    assert REQUEST_FLOW[S.REVIEW] == frozenset({S.ACCEPTED, S.DROPPED})
    assert REQUEST_FLOW[S.REVIEW_THIN] == frozenset({S.ACCEPTED, S.DROPPED})
    assert REQUEST_FLOW[S.DECLINED] == frozenset({S.DROPPED})
    # Only `Ledger.take_over` and `Ledger.resume` move a failed request to launched.
    assert REQUEST_FLOW[S.FAILED] == frozenset(
        {S.REVIEW, S.REVIEW_THIN, S.DECLINED, S.DROPPED}
    )


def _failed(ledger: Ledger, block: str = "fix", **extra: Any) -> Request:
    request = _reserved(ledger, block)
    _force(ledger, request.request_id, S.FAILED, reason="run failed", **extra)
    found = ledger.request(request.request_id)
    assert found is not None
    return found


def test_a_takeover_moves_a_failed_request_back_to_launched(
    ledger: Ledger, clock: Clock
) -> None:
    failed = _failed(ledger)
    rid = failed.request_id
    with pytest.raises(IllegalTransitionError):
        ledger.transition(rid, expect=S.FAILED, to=S.LAUNCHED)

    clock.advance(days=9)
    taken = ledger.take_over(rid, worker_agent=" coder-2 ", worker_run="run-2")
    assert (taken.state, taken.reason, taken.state_since) == (
        S.LAUNCHED,
        None,
        clock.now,
    )
    assert (taken.worker_agent, taken.worker_run) == ("coder-2", "run-2")
    assert taken.first_worker == failed.bead_id and taken.lead_agent is None
    assert taken.bead_id == failed.bead_id and taken.generation == failed.generation
    assert ledger.active_request_for_worker("coder-2") == taken
    with pytest.raises(StaleStateError):
        ledger.take_over(rid, worker_agent="coder-3", worker_run="run-3")

    # The next one replaces that worker, but never the name of the first.
    ledger.transition(rid, expect=S.LAUNCHED, to=S.FAILED, reason="run failed")
    with pytest.raises(IllegalTransitionError, match="already had"):
        ledger.take_over(rid, worker_agent="coder-2", worker_run="run-2")
    again = ledger.take_over(rid, worker_agent="coder-3", worker_run="run-3")
    assert (again.worker_agent, again.first_worker) == ("coder-3", failed.bead_id)


def test_a_takeover_replaces_a_swarms_lead(ledger: Ledger) -> None:
    failed = _failed(ledger, mode="research", lead_agent="km.plan", worker_agent="km.a")
    taken = ledger.take_over(
        failed.request_id, worker_agent="coder-2", worker_run="run-2"
    )
    assert (taken.lead_agent, taken.first_worker) == ("coder-2", "km.plan")
    assert ledger.active_request_for_lead("coder-2") == taken


@pytest.mark.parametrize("state", sorted(set(REQUEST_FLOW) - {S.FAILED}))
def test_no_other_state_can_be_taken_over(ledger: Ledger, state: LedgerState) -> None:
    request = _reserved(ledger)
    _force(ledger, request.request_id, state, reason="r")
    before = ledger.request(request.request_id)
    with pytest.raises(StaleStateError):
        ledger.take_over(request.request_id, worker_agent="a", worker_run="r")
    assert ledger.request(request.request_id) == before


def test_a_launched_request_changes_hands_and_stays_launched(
    ledger: Ledger, clock: Clock
) -> None:
    request = _reserved(ledger)
    _force(ledger, request.request_id, S.LAUNCHED)
    before = ledger.request(request.request_id)
    assert before is not None
    clock.advance(hours=1)
    for name, run in (("coder-2", "run-2"), ("coder-3", "run-3")):
        taken = ledger.take_over(
            request.request_id, worker_agent=name, worker_run=run, expect=S.LAUNCHED
        )
        assert (taken.worker_agent, taken.worker_run) == (name, run)
        assert (taken.state, taken.state_since) == (S.LAUNCHED, before.state_since)
        assert taken.first_worker == before.bead_id
    with pytest.raises(StaleStateError):
        ledger.take_over(request.request_id, worker_agent="a", worker_run="r")


@pytest.mark.parametrize("note", ["running", "declined", None])
def test_a_declined_request_goes_on_only_when_its_card_does(
    ledger: Ledger, note: str | None
) -> None:
    request = _reserved(ledger)
    _force(ledger, request.request_id, S.DECLINED, note_state=note)
    takeover = {"worker_agent": "coder-2", "worker_run": "r2", "expect": S.DECLINED}
    if note == "running":
        taken = ledger.take_over(request.request_id, **takeover)
        assert (taken.state, taken.worker_agent) == (S.LAUNCHED, "coder-2")
        return
    with pytest.raises(IllegalTransitionError, match="not at work"):
        ledger.take_over(request.request_id, **takeover)


@pytest.mark.parametrize("expect", [S.LAUNCHED, S.DECLINED])
def test_a_swarm_that_did_not_fail_keeps_its_worker(
    ledger: Ledger, expect: LedgerState
) -> None:
    request = _reserved(ledger)
    _force(ledger, request.request_id, expect, mode="research", note_state="running")
    with pytest.raises(IllegalTransitionError, match="swarm"):
        ledger.take_over(
            request.request_id, worker_agent="a", worker_run="r", expect=expect
        )


def test_a_reviewed_request_has_no_worker_to_replace(ledger: Ledger) -> None:
    request = _reserved(ledger)
    _force(ledger, request.request_id, S.REVIEW)
    with pytest.raises(IllegalTransitionError, match="cannot be taken over"):
        ledger.take_over(
            request.request_id, worker_agent="a", worker_run="r", expect=S.REVIEW
        )


@pytest.mark.parametrize("to", [S.REVIEW, S.REVIEW_THIN])
def test_a_declined_request_is_corrected_only_behind_its_card(
    ledger: Ledger, to: LedgerState
) -> None:
    request = _reserved(ledger)
    rid = request.request_id
    _force(ledger, rid, S.DECLINED, note_state="declined", reason="r")
    with pytest.raises(IllegalTransitionError, match="does not say"):
        ledger.correct_coderless(rid, to=to)
    ledger.annotate(rid, expect=S.DECLINED, note_state=str(to))
    with pytest.raises(IllegalTransitionError, match="not a legal move"):
        ledger.correct_coderless(rid, to=S.LAUNCHED)
    corrected = ledger.correct_coderless(rid, to=to)
    assert (corrected.state, corrected.reason) == (to, None)
    with pytest.raises(StaleStateError):
        ledger.correct_coderless(rid, to=to)


def test_a_replaced_or_unnamed_takeover_is_refused(ledger: Ledger) -> None:
    failed = _failed(ledger)
    for agent, run in (("", "run-2"), ("coder-2", " ")):
        with pytest.raises(LedgerError, match="needs the new worker"):
            ledger.take_over(failed.request_id, worker_agent=agent, worker_run=run)
    ledger.reserve_redo(
        failed,
        destination=DEST,
        visibility="private",
        fingerprint="f" * 16,
        change_id="change-1",
    )
    with pytest.raises(StaleStateError, match="replaced"):
        ledger.take_over(failed.request_id, worker_agent="a", worker_run="r")
    assert ledger.request(failed.request_id) == failed


def test_a_resumed_request_keeps_its_worker(ledger: Ledger, clock: Clock) -> None:
    failed = _failed(ledger, worker_agent="coder", worker_run="run-1")
    rid = failed.request_id
    with pytest.raises(IllegalTransitionError):
        ledger.transition(rid, expect=S.FAILED, to=S.LAUNCHED)
    clock.advance(minutes=1)
    resumed = ledger.resume(rid)
    assert (resumed.state, resumed.reason) == (S.LAUNCHED, None)
    assert resumed.state_since == clock.now
    assert (resumed.worker_agent, resumed.worker_run) == ("coder", "run-1")
    assert resumed.first_worker is None
    with pytest.raises(StaleStateError, match="no longer failed"):
        ledger.resume(rid)


def test_a_replaced_request_is_not_resumed(ledger: Ledger) -> None:
    failed = _failed(ledger)
    ledger.reserve_redo(
        failed,
        destination=DEST,
        visibility="private",
        fingerprint="f" * 16,
        change_id="change-1",
    )
    with pytest.raises(StaleStateError, match="replaced"):
        ledger.resume(failed.request_id)
    assert ledger.request(failed.request_id) == failed


def test_asking_for_a_notification_does_not_claim_it(ledger: Ledger) -> None:
    assert not ledger.has_notified("a")
    assert ledger.claim_notification("a") and ledger.has_notified("a")
    assert not ledger.claim_notification("a") and not ledger.has_notified("b")


def test_the_happy_path(ledger: Ledger, clock: Clock) -> None:
    request = _reserved(ledger)
    rid = request.request_id
    steps: list[tuple[LedgerState, LedgerState, dict[str, Any]]] = [
        (S.RESERVED, S.DRAFTED, {"bead_id": "sase-7"}),
        (S.DRAFTED, S.CLAIMED, {}),
        (S.CLAIMED, S.GATED, {"gate_request_id": "gate-1"}),
        (S.GATED, S.LAUNCHING, {}),
        (S.LAUNCHING, S.LAUNCHED, {}),
        (S.LAUNCHED, S.REVIEW, {}),
    ]
    for expect, to, extra in steps:
        clock.advance(seconds=10)
        moved = ledger.transition(rid, expect=expect, to=to, **extra)
        assert (moved.state, moved.state_since) == (to, clock.now)
    done = ledger.request(rid)
    assert done is not None
    assert (done.bead_id, done.gate_request_id) == ("sase-7", "gate-1")
    assert (done.launch_attempts, done.failure_count) == (1, 0)
    assert done.is_terminal
    assert ledger.request_for_bead("sase-7") == done


def test_request_compare_and_set(ledger: Ledger) -> None:
    request = _reserved(ledger)
    with pytest.raises(StaleStateError, match="is reserved, not drafted"):
        ledger.transition(request.request_id, expect=S.DRAFTED, to=S.CLAIMED)
    with pytest.raises(LedgerError, match="no request nope"):
        ledger.transition("nope", expect=S.RESERVED, to=S.DRAFTED, bead_id="b")


def test_drafted_needs_a_bead_and_a_bead_never_changes(ledger: Ledger) -> None:
    rid = _reserved(ledger).request_id
    with pytest.raises(IllegalTransitionError, match="drafted needs the bead"):
        ledger.transition(rid, expect=S.RESERVED, to=S.DRAFTED)
    ledger.transition(rid, expect=S.RESERVED, to=S.DRAFTED, bead_id="sase-1")
    with pytest.raises(IllegalTransitionError, match="already has bead sase-1"):
        ledger.transition(rid, expect=S.DRAFTED, to=S.CLAIMED, bead_id="sase-2")
    # The same bead again is fine (an idempotent retry).
    claimed = ledger.transition(rid, expect=S.DRAFTED, to=S.CLAIMED, bead_id="sase-1")
    assert claimed.bead_id == "sase-1"


def test_one_bead_belongs_to_one_request(ledger: Ledger) -> None:
    one = _reserved(ledger, "one").request_id
    two = _reserved(ledger, "two").request_id
    ledger.transition(one, expect=S.RESERVED, to=S.DRAFTED, bead_id="sase-1")
    with pytest.raises(LedgerError, match="refused the requests update"):
        ledger.transition(two, expect=S.RESERVED, to=S.DRAFTED, bead_id="sase-1")


def test_gated_needs_a_gate_request_id(ledger: Ledger) -> None:
    rid = _reserved(ledger).request_id
    _force(ledger, rid, S.CLAIMED, gate_request_id=None)
    with pytest.raises(IllegalTransitionError, match="gated needs the gate"):
        ledger.transition(rid, expect=S.CLAIMED, to=S.GATED)


def test_held_remembers_where_it_was_and_resumes_only_there(
    ledger: Ledger, clock: Clock
) -> None:
    rid = _reserved(ledger).request_id
    ledger.transition(rid, expect=S.RESERVED, to=S.DRAFTED, bead_id="sase-1")
    with pytest.raises(IllegalTransitionError, match="held needs a reason"):
        ledger.transition(rid, expect=S.DRAFTED, to=S.HELD)
    held = ledger.transition(rid, expect=S.DRAFTED, to=S.HELD, reason="changed")
    assert (held.held_from, held.held_since, held.reason) == (
        S.DRAFTED,
        clock.now,
        "changed",
    )
    clock.advance(hours=1)
    rewritten = ledger.transition(rid, expect=S.HELD, to=S.HELD, reason="ID collision")
    assert (rewritten.held_from, rewritten.held_since) == (S.DRAFTED, NOON)
    assert rewritten.reason == "ID collision"
    with pytest.raises(IllegalTransitionError, match="held from drafted"):
        ledger.transition(rid, expect=S.HELD, to=S.RESERVED)
    resumed = ledger.transition(rid, expect=S.HELD, to=S.DRAFTED)
    assert (resumed.held_from, resumed.held_since, resumed.reason) == (
        None,
        None,
        None,
    )


def test_launch_attempts_and_failures_are_counted(ledger: Ledger) -> None:
    rid = _reserved(ledger).request_id
    _force(ledger, rid, S.GATED)
    for _ in range(2):
        ledger.transition(rid, expect=S.GATED, to=S.LAUNCHING)
        ledger.transition(rid, expect=S.LAUNCHING, to=S.GATED, reason="launch failed")
    counted = ledger.request(rid)
    assert counted is not None
    assert (counted.launch_attempts, counted.failure_count) == (2, 2)
    ledger.transition(rid, expect=S.GATED, to=S.REVOKED, reason="handed to triage")
    revoked = ledger.request(rid)
    assert revoked is not None and revoked.failure_count == 2  # gated -> revoked
    # A request handed to triage can still be launched from its bead.
    launched = ledger.transition(rid, expect=S.REVOKED, to=S.LAUNCHED)
    assert launched.reason is None


def test_a_launch_that_fails_outright_counts(ledger: Ledger) -> None:
    rid = _reserved(ledger).request_id
    _force(ledger, rid, S.LAUNCHING)
    failed = ledger.transition(rid, expect=S.LAUNCHING, to=S.FAILED, reason="no proc")
    assert failed.failure_count == 1


# --------------------------------------------------------------------------- #
# Lookups, notifications, trips, fingerprints
# --------------------------------------------------------------------------- #


def test_lookups(ledger: Ledger) -> None:
    one = _reserved(ledger, "one")
    two = _reserved(ledger, "two")
    _force(ledger, two.request_id, S.FAILED)
    assert [r.request_id for r in ledger.requests()] == [
        one.request_id,
        two.request_id,
    ]
    assert [r.request_id for r in ledger.requests(S.FAILED)] == [two.request_id]
    assert ledger.request("missing") is None
    assert ledger.request_for_bead("missing") is None
    assert ledger.current_request("nowhere#^x") is None
    assert ledger.live_requests_matching("bob.md", "digest-one") == (
        ledger.request(one.request_id),
    )
    assert ledger.live_requests_matching("bob.md", "digest-two") == ()  # terminal
    assert ledger.live_requests_matching("other.md", "digest-one") == ()


def test_each_notification_posts_once(ledger: Ledger) -> None:
    assert ledger.claim_notification("failed:abc", request_id="r1") is True
    assert ledger.claim_notification("failed:abc", request_id="r1") is False
    assert ledger.claim_notification("failed:def") is True


def test_trips(ledger: Ledger, clock: Clock) -> None:
    assert ledger.active_trip() is None
    assert ledger.clear_trip() is None
    with pytest.raises(LedgerError, match="needs a reason"):
        ledger.trip("  ")
    first = ledger.trip("2 failed launches in a row")
    clock.advance(minutes=1)
    again = ledger.trip("another reason")
    assert again == first  # the first reason sticks
    cleared = ledger.clear_trip()
    assert cleared is not None
    assert (cleared.id, cleared.cleared_at) == (first.id, clock.now)
    assert ledger.active_trip() is None
    assert ledger.trip("again").id != first.id


def test_request_fingerprint_tracks_every_part() -> None:
    base = {
        "intent_digest": "a" * 12,
        "destination": DEST,
        "visibility": "private",
        "mode": "direct",
    }
    fingerprint = request_fingerprint(**base)
    assert len(fingerprint) == 16
    assert request_fingerprint(**base) == fingerprint
    for change in (
        {"intent_digest": "b" * 12},
        {"destination": Destination(DEST.key, "renamed")},
        {"visibility": "public"},
        {"mode": "plan"},
    ):
        assert request_fingerprint(**{**base, **change}) != fingerprint
    assert (
        request_fingerprint(**base, sase_block_digest="sha256:" + "a" * 64)
        != fingerprint
    )
    assert request_fingerprint(
        **base,
        sase_block_digest="sha256:" + "a" * 64,
        requires_cmdsub_gate=True,
    ) != request_fingerprint(**base, sase_block_digest="sha256:" + "a" * 64)


def test_request_digest_is_twelve_hex() -> None:
    digest = request_digest("anything")
    assert len(digest) == 12
    assert int(digest, 16) >= 0


def test_an_unknown_synchronous_mode_refuses(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="synchronous mode 'SOMETIMES'"):
        Ledger.connect(tmp_path / "x.sqlite", synchronous="SOMETIMES")  # type: ignore[arg-type]
    assert not (tmp_path / "x.sqlite").exists()


def test_production_ledgers_sync_fully(tmp_path: Path) -> None:
    ledger = Ledger.connect(tmp_path / "x.sqlite")
    assert _raw(ledger).execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    ledger.close()


def test_request_ids_are_random_uuid4s_by_default(tmp_path: Path) -> None:
    ledger = Ledger.connect(tmp_path / "x.sqlite", clock=Clock(), synchronous="OFF")
    request = _reserve(ledger, _anchored(ledger))
    assert uuid.UUID(request.request_id).version == 4
    assert request.digest_ok
    ledger.close()


def test_a_state_from_the_other_table_is_never_a_legal_source() -> None:
    with pytest.raises(IllegalTransitionError, match="not a state of this row"):
        check_transition(OBSERVATION_FLOW, S.DRAFTED, S.HELD, reason="why")


# --------------------------------------------------------------------------- #
# Launch-gate bookkeeping (schema v2)
# --------------------------------------------------------------------------- #


def _claimed(ledger: Ledger, block: str = "fix") -> Request:
    request = _reserved(ledger, block)
    rid = request.request_id
    ledger.transition(rid, expect=S.RESERVED, to=S.DRAFTED, bead_id=f"sase-{block}")
    return ledger.transition(rid, expect=S.DRAFTED, to=S.CLAIMED)


def test_a_claim_records_that_the_note_exists(ledger: Ledger) -> None:
    request = _reserved(ledger)
    assert request.note_state is None and not request.has_note
    claimed = _claimed(ledger, "other")
    assert claimed.note_state == "claimed" and claimed.has_note


def test_stage_gate_records_the_gate_before_it_exists(
    ledger: Ledger, clock: Clock
) -> None:
    request = _claimed(ledger)
    gated = ledger.stage_gate(
        request.request_id, expect=S.CLAIMED, gate_request_id="bob-launch-sase-fix"
    )
    assert gated.state is S.GATED and gated.reason is None
    assert gated.gate_request_id == "bob-launch-sase-fix"
    assert gated.gates_staged == 1 and gated.gate_state == "pending"
    clock.advance(minutes=5)
    again = ledger.stage_gate(
        request.request_id, expect=S.GATED, gate_request_id="bob-launch-sase-fix-2"
    )
    assert again.gates_staged == 2 and again.state_since == gated.state_since
    assert ledger.requests_for_gate("bob-launch-sase-fix") == ()
    assert [
        r.request_id for r in ledger.requests_for_gate("bob-launch-sase-fix-2")
    ] == [request.request_id]


def test_stage_gate_refuses_other_states(ledger: Ledger) -> None:
    request = _reserved(ledger)
    with pytest.raises(StaleStateError):
        ledger.stage_gate(request.request_id, expect=S.CLAIMED, gate_request_id="g")
    with pytest.raises(IllegalTransitionError, match="cannot be given a launch gate"):
        ledger.stage_gate(request.request_id, expect=S.RESERVED, gate_request_id="g")
    with pytest.raises(LedgerError, match="no request"):
        ledger.stage_gate("nope", expect=S.CLAIMED, gate_request_id="g")


def test_stage_gate_refuses_a_grant_backed_request(ledger: Ledger) -> None:
    request = _claimed(ledger)
    ledger.annotate(request.request_id, expect=S.CLAIMED, grant_state="intent")
    with pytest.raises(IllegalTransitionError, match="grant-backed"):
        ledger.stage_gate(
            request.request_id, expect=S.CLAIMED, gate_request_id="bob-launch-x"
        )
    found = ledger.request(request.request_id)
    assert found is not None and found.state is S.CLAIMED
    assert found.grant_state == "intent"


def test_annotate_records_follow_through_facts_only(
    ledger: Ledger, clock: Clock
) -> None:
    request = _reserved(ledger)
    clock.advance(minutes=1)
    noted = ledger.annotate(
        request.request_id,
        expect=S.RESERVED,
        launch_submitted_at=clock.now,
        bead_settled="closed",
    )
    assert noted.launch_submitted_at == clock.now
    assert noted.bead_settled == "closed" and noted.updated_at == clock.now
    assert noted.state is S.RESERVED and noted.state_since == request.state_since
    with pytest.raises(LedgerError, match="annotate cannot write reason, state"):
        ledger.annotate(request.request_id, expect=S.RESERVED, state="x", reason="y")
    with pytest.raises(StaleStateError):
        ledger.annotate(request.request_id, expect=S.DRAFTED, bead_settled="x")


def test_approved_and_acknowledged_launches(ledger: Ledger, clock: Clock) -> None:
    request = _claimed(ledger)
    rid = request.request_id
    ledger.stage_gate(rid, expect=S.CLAIMED, gate_request_id="g")
    launching = ledger.transition(rid, expect=S.GATED, to=S.LAUNCHING)
    assert launching.approved and not launching.acknowledged
    submitted = ledger.annotate(rid, expect=S.LAUNCHING, launch_submitted_at=clock.now)
    assert not submitted.approved
    acked = ledger.annotate(
        rid, expect=S.LAUNCHING, launch_proc_id="p-1", launch_acked_at=clock.now
    )
    assert acked.acknowledged and acked.launch_proc_id == "p-1"


def test_a_waiting_writer_gets_the_lock_once_it_is_free() -> None:
    sleeps: list[float] = []
    waiting = writer_lock(wait_seconds=0.05, sleep=sleeps.append)
    with writer_lock(), pytest.raises(LedgerBusyError), waiting:
        pass  # pragma: no cover - never reached
    assert sleeps  # it polled before giving up
    with open_ledger(wait_seconds=5) as ledger:
        assert ledger.schema_version == SCHEMA_VERSION


def _attach(ledger: Ledger, **changes: Any) -> Request:
    options: dict[str, Any] = {
        "anchor": "bob.md#^fix",
        "block_id": "fix",
        "residence": "bob.md",
        "intent_digest": LINE.intent_digest,
        "destination": DEST,
        "visibility": "private",
        "worker_agent": "worker",
        "worker_run": "20261215170000",
        "claim_source": "cli",
    }
    result = ledger.reserve_attached(**(options | changes))
    assert result.created
    return result.request


@pytest.mark.parametrize("plans", [False, True])
def test_planner_owned_reads_the_size_a_block_stores_exactly_when_it_plans(
    ledger: Ledger, plans: bool
) -> None:
    from bob_sase.sase_block import block_size

    recipe: dict[str, Any] = {
        "mode": "research",
        "sase_block_digest": "sha256:" + "a" * 64,
        "bead_size": block_size(plan_requested=plans),
    }
    request = _attach(ledger, **recipe)
    assert request.planner_owned is plans
    # The size alone proves nothing: other modes and blockless claims never plan
    # through a swarm.
    assert not replace(request, mode="plan").planner_owned
    assert not replace(request, sase_block_digest=None).planner_owned
    assert not replace(request, bead_size=None).planner_owned


def test_attach_uses_no_observation_or_budget_and_chains_terminal_generation(
    ledger: Ledger,
) -> None:
    lead = "research.test.final"
    first = _attach(
        ledger,
        mode="research",
        worker_agent=lead,
        lead_agent=lead,
        claim_source="skill",
    )
    assert first.state is S.RESERVED and first.generation == 1
    assert first.digest_ok and first.claim_source == "skill"
    assert first.mode == "research" and first.worker_run == "20261215170000"
    assert ledger.active_request_for_worker(lead) == first
    assert ledger.active_request_for_lead(lead) == first
    assert ledger.active_request_for_worker("unknown") is None
    for prior in (None, first.request_id):
        with pytest.raises(IllegalTransitionError):
            _attach(ledger, supersedes=prior)
    ledger.transition(first.request_id, expect=S.RESERVED, to=S.DROPPED)
    assert ledger.active_request_for_worker(lead) is None
    assert ledger.active_request_for_lead(lead) is None
    for prior in (None, "wrong"):
        with pytest.raises(StaleStateError):
            _attach(ledger, supersedes=prior)
    second = _attach(ledger, claim_source="macro", supersedes=first.request_id)
    assert second.generation == 2 and second.claim_source == "macro"
    assert second.request_id != first.request_id
    assert ledger.current_request(first.anchor) == second
    assert ledger.observations() == ()
    assert ledger.budget_used(new_york_day(NOON)) == 0
    assert _raw(ledger).execute("SELECT count(*) FROM budget").fetchone()[0] == 0
    # An autonomous redo of attached work has to earn its own launch.
    dropped = ledger.transition(second.request_id, expect=S.RESERVED, to=S.DROPPED)
    redo = ledger.reserve_redo(
        dropped,
        change_id="redo",
        destination=DEST,
        visibility="private",
        fingerprint="redo",
        sase_block_digest="sha256:" + "b" * 64,
        requires_cmdsub_gate=True,
        bead_size="large",
        research_linker=True,
        mode="plan",
    ).request
    assert redo.generation == 3 and redo.claim_source == "intake"
    assert redo.sase_block_digest == "sha256:" + "b" * 64
    assert redo.requires_cmdsub_gate and redo.effective_size == "large"
    assert redo.research_linker and redo.mode == "plan"
    assert redo.worker_agent is redo.worker_run is redo.lead_agent is None
    assert ledger.budget_used(new_york_day(NOON)) == 1


@pytest.mark.parametrize(
    "invalid",
    [
        {"claim_source": "intake"},
        {"claim_source": "other"},
        {"worker_run": ""},
        {"worker_agent": " "},
        {"block_id": ""},
        {"mode": "auto"},
    ],
)
def test_invalid_attachment_leaves_no_generation(
    ledger: Ledger, invalid: dict[str, str]
) -> None:
    with pytest.raises(LedgerError):
        _attach(ledger, **invalid)
    assert ledger.requests() == ()


def test_mode_upgrade_is_compare_and_set_and_one_way(ledger: Ledger) -> None:
    req = _attach(ledger)
    key = req.request_id
    with pytest.raises(StaleStateError):
        ledger.upgrade_mode(key, expect=S.LAUNCHED, to_mode="plan")
    with pytest.raises(IllegalTransitionError):
        ledger.upgrade_mode(key, expect=S.RESERVED, to_mode="research")
    with pytest.raises(LedgerError, match="annotate"):
        ledger.annotate(key, expect=S.RESERVED, mode="plan")
    assert ledger.request(key) == req
    ledger.transition(
        key, expect=S.RESERVED, to=S.DRAFTED, bead_id="bob-1", enforced=True
    )
    ledger.transition(key, expect=S.DRAFTED, to=S.CLAIMED)
    ledger.transition(key, expect=S.CLAIMED, to=S.LAUNCHED)
    upgraded = ledger.upgrade_mode(key, expect=S.LAUNCHED, to_mode="plan")
    assert upgraded.mode == "plan" and upgraded.state is S.LAUNCHED
    assert upgraded.fingerprint == req.fingerprint and upgraded.bead_id == "bob-1"
    assert ledger.active_request_for_worker("worker") == upgraded
    for target in ("direct", "plan", "research"):
        with pytest.raises(IllegalTransitionError):
            ledger.upgrade_mode(key, expect=S.LAUNCHED, to_mode=target)


# --------------------------------------------------------------------------- #
# Lending the lock, and running alone
# --------------------------------------------------------------------------- #


def test_lending_lets_another_writer_in_and_names_what_it_changed(clock: Clock) -> None:
    with open_ledger(clock=clock) as ledger:
        mine, theirs = _reserved(ledger), _reserved(ledger, "other")
        with ledger.lent(5) as changed, open_ledger(clock=clock) as other:
            other.annotate(theirs.request_id, expect=S.RESERVED, cancel_seen_at=NOON)
            made = _reserved(other, "new")
        assert changed == {theirs.request_id, made.request_id}
        # The lock is back: nobody else gets it, and this ledger writes again.
        with pytest.raises(LedgerBusyError), open_ledger(clock=clock):
            pass  # pragma: no cover - never reached
        ledger.annotate(mine.request_id, expect=S.RESERVED, cancel_seen_at=NOON)


def test_a_ledger_whose_lock_does_not_come_back_writes_nothing(clock: Clock) -> None:
    with open_ledger(clock=clock) as ledger:
        lent = ledger.lent(0)
        lent.__enter__()
        with writer_lock():
            with pytest.raises(LedgerBusyError):
                ledger.set_meta("k", "too early")
            with pytest.raises(LedgerBusyError):
                lent.__exit__(None, None, None)
        with pytest.raises(LedgerBusyError):
            ledger.set_meta("k", "too late")
        assert ledger.get_meta("k") is None


def test_a_mere_sighting_by_another_writer_is_no_change(clock: Clock) -> None:
    with open_ledger(clock=clock) as ledger:
        seen, noted = _reserved(ledger), _reserved(ledger, "other")
        for request in (seen, noted):
            ledger.annotate(request.request_id, expect=S.RESERVED, note_reason="a")
        with ledger.lent(5) as changed, open_ledger(clock=clock) as other:
            clock.advance(seconds=60)
            other.annotate(seen.request_id, expect=S.RESERVED, note_reason="a")
            other.annotate(noted.request_id, expect=S.RESERVED, note_reason="b")
        assert changed == {noted.request_id}
        again = ledger.request(seen.request_id)
        assert again is not None and again.updated_at == clock()


def test_the_wait_for_the_lock_is_asked_for_when_the_body_is_done(clock: Clock) -> None:
    asked: list[str] = []

    def wait() -> float:
        asked.append("wait")
        return 5.0

    with open_ledger(clock=clock) as ledger:
        with ledger.lent(wait):
            asked.append("body")
        assert asked == ["body", "wait"]


def test_a_ledger_without_a_lock_lends_nothing(ledger: Ledger) -> None:
    with ledger.lent(0) as changed:
        ledger.set_meta("k", "v")
    assert changed == set() and ledger.get_meta("k") == "v"


def test_a_waiting_writer_goes_before_one_that_lent_the_lock() -> None:
    """Without a turn, a long run would take the lock right back every time."""
    order: list[str] = []
    waits = threading.Event()

    def poll(seconds: float) -> None:
        waits.set()
        time.sleep(0.01)

    def lane() -> None:
        with writer_lock(wait_seconds=10, sleep=poll):
            order.append("lane")

    waiter = threading.Thread(target=lane)
    with writer_lock() as lock:
        waiter.start()
        assert waits.wait(timeout=10)
        lock.release()
        lock.take(10)
        order.append("tick")
    waiter.join(timeout=10)
    assert order == ["lane", "tick"]


def test_only_one_run_of_a_name_at_a_time() -> None:
    with only_run("lane"):
        with only_run("tick"), writer_lock():
            pass  # another job, and the ledger, are free
        busy = pytest.raises(LedgerBusyError, match="another dispatch lane")
        with busy, only_run("lane"):
            pass  # pragma: no cover - never reached
    with only_run("lane"):
        pass


# --------------------------------------------------------------------------- #
# When a tag came, and when its agent was admitted
# --------------------------------------------------------------------------- #


def test_v18_starts_with_no_known_arrival(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:17])
    conn.execute(
        "INSERT INTO observations (locator, occurrence, residence, intent_digest, "
        "state, sightings, first_seen, last_seen, state_since) "
        "VALUES ('bob.md#^old', 0, 'bob.md', 'old', 'observed', 1, ?, ?, ?)",
        (NOON.isoformat(),) * 3,
    )
    conn.close()

    ledger = Ledger.connect(path)
    (old,) = ledger.observations()
    assert old.arrived_at is None
    assert _reserved(ledger).admitted_at is None
    ledger.close()


def test_a_request_keeps_the_time_its_tag_came(ledger: Ledger, clock: Clock) -> None:
    came = NOON - timedelta(seconds=4)
    assert ledger.observe(LINE, arrived_at=came).arrived_at == came
    # A second sighting and an edit do not make the tag any newer.
    clock.advance(seconds=10)
    assert ledger.observe(LINE, arrived_at=NOON).arrived_at == came
    edited = ObservedLine(LINE.locator, 0, LINE.residence, "bbbbbbbbbbbb")
    assert ledger.observe(edited).arrived_at == came
    request = _reserve(ledger, _anchored(ledger, edited))
    assert request.tag_arrived_at == came
    admitted = ledger.annotate(
        request.request_id, expect=S.RESERVED, admitted_at=clock.now
    )
    assert admitted.admitted_at == clock.now


def test_a_refused_tag_came_when_it_was_mended(ledger: Ledger, clock: Clock) -> None:
    obs = ledger.observe(LINE)
    assert obs.arrived_at == NOON
    ledger.transition_observation(obs.id, expect=S.OBSERVED, to=S.SETTLED)
    ledger.transition_observation(
        obs.id, expect=S.SETTLED, to=S.REFUSED, reason="no_project"
    )
    clock.advance(hours=1)
    mended = ObservedLine(LINE.locator, 0, LINE.residence, "bbbbbbbbbbbb")
    assert ledger.observe(mended).arrived_at == clock.now


def _waiting(ledger: Ledger, state: str = "waiting") -> int:
    obs_id = _anchored(ledger)
    ledger.transition_observation(
        obs_id, expect=S.ANCHORED, to=S.ANCHORED, reason=f"{WAITS}{state}"
    )
    return obs_id


def test_an_anchored_tag_remembers_what_kind_of_wait_holds_it(ledger: Ledger) -> None:
    obs_id = _waiting(ledger)
    waiting = ledger.observation(obs_id)
    assert waiting is not None
    assert (waiting.state, waiting.wait_state) == (S.ANCHORED, "waiting")
    assert waiting.block_id == "fix"
    ledger.transition_observation(
        obs_id, expect=S.ANCHORED, to=S.ANCHORED, reason=f"{WAITS}needs_you"
    )
    # The next sighting of the same text changes nothing about that.
    line = ObservedLine("bob.md#^fix", 0, "bob.md", LINE.intent_digest)
    assert ledger.observe(line).wait_state == "needs_you"
    # Only an anchored tag waits, whatever its reason looks like.
    refused = ledger.transition_observation(
        obs_id, expect=S.ANCHORED, to=S.REFUSED, reason=f"{WAITS}waiting"
    )
    assert refused.wait_state is None


def test_a_waiting_tag_came_when_its_wait_ended(ledger: Ledger, clock: Clock) -> None:
    obs_id = _waiting(ledger)
    clock.advance(hours=3)
    free = ledger.transition_observation(obs_id, expect=S.ANCHORED, to=S.ANCHORED)
    assert (free.wait_state, free.reason) == (None, None)
    assert free.arrived_at == clock.now
    # Once it is free, nothing makes it any newer.
    clock.advance(hours=1)
    ledger.transition_observation(obs_id, expect=S.ANCHORED, to=S.ANCHORED)
    assert _reserve(ledger, obs_id).tag_arrived_at == clock.now - timedelta(hours=1)


def test_an_edit_during_the_wait_makes_the_tag_new(
    ledger: Ledger, clock: Clock
) -> None:
    _waiting(ledger)
    clock.advance(hours=3)
    edited = ObservedLine("bob.md#^fix", 0, "bob.md", "bbbbbbbbbbbb")
    obs = ledger.observe(edited)
    assert (obs.state, obs.wait_state, obs.arrived_at) == (S.OBSERVED, None, clock.now)


def test_withdrawal_is_atomic_and_survives_reopen(
    ledger: Ledger, clock: Clock, tmp_path: Path
) -> None:
    obs = _anchored(ledger)
    req = _reserve(ledger, obs)
    other = _reserved(ledger, "other")
    clock.advance(hours=1)
    with pytest.raises(StaleStateError):
        ledger.withdraw(req.request_id, expect=S.DRAFTED, reason="task changed")
    conn = _raw(ledger)
    conn.execute(
        "CREATE TRIGGER crash BEFORE UPDATE ON observations BEGIN "
        "SELECT RAISE(ABORT, 'crash'); END"
    )

    def withdraw() -> Request:
        return ledger.withdraw(
            req.request_id,
            expect=S.RESERVED,
            reason="task changed",
            bead_id="sase-1",
            note_state="claimed",
            intent_digest="new",
        )

    with pytest.raises(sqlite3.IntegrityError, match="crash"):
        withdraw()
    assert ledger.request(req.request_id) == req
    assert ledger.observation(obs).state is S.RESERVED
    conn.execute("DROP TRIGGER crash")
    dropped = withdraw()
    assert dropped.never_claimed and dropped.cleanup_pending
    assert dropped.note_state == "claimed"
    ledger.close()
    again = Ledger.connect(tmp_path / "dispatch.sqlite")
    try:
        assert again.request(req.request_id) == dropped
        assert again.request(other.request_id) == other
        reset = again.observation(obs)
        assert reset and reset.block_id == "fix" and reset.intent_digest == "new"
        assert reset.state is S.OBSERVED and reset.sightings == 1
        assert reset.request_id is reset.reason is None
        assert reset.first_seen == reset.last_seen == reset.arrived_at == clock.now
        assert reset.state_since == clock.now
    finally:
        again.close()


@pytest.mark.parametrize(
    "evidence",
    [
        {"claim_source": "cli"},
        {"worker_run": "a"},
        {"redo_change_id": "redo"},
        {"launch_attempts": 1},
        {"launch_proc_id": "proc"},
        {"launch_acked_at": NOON},
        {"gate_request_id": "gate"},
        {"grant_state": "revoked"},
        {"admitted_at": NOON},
        {"bead_settled": "ready"},
        {"note_facts": "{}"},
    ],
)
def test_missing_note_does_not_erase_work(
    ledger: Ledger, evidence: dict[str, Any]
) -> None:
    req = replace(_reserved(ledger), **evidence)
    assert not req.awaits_claim
    assert not replace(req, state=S.DROPPED, reason="task closed").never_claimed


def test_withdrawal_rechecks_claim_evidence_and_bead(ledger: Ledger) -> None:
    req = _reserved(ledger)
    ledger.transition(req.request_id, expect=S.RESERVED, to=S.DRAFTED, bead_id="sase-1")
    with pytest.raises(IllegalTransitionError):
        ledger.withdraw(
            req.request_id, expect=S.DRAFTED, bead_id="sase-2", reason="gone"
        )
    ledger.annotate(req.request_id, expect=S.DRAFTED, note_state="claimed")
    with pytest.raises(StaleStateError):
        ledger.withdraw(req.request_id, expect=S.DRAFTED, reason="gone")


def test_withdraw_rechecks_the_row_and_removes_only_its_own_observations(
    ledger: Ledger,
) -> None:
    req, other = _reserved(ledger), _reserved(ledger, "other")
    ledger.transition(req.request_id, expect=S.RESERVED, to=S.HELD, reason="wait")
    with pytest.raises(StaleStateError):
        ledger.withdraw(req.request_id, expect=S.RESERVED, reason="gone")
    assert len(ledger.observations()) == 2
    dropped = ledger.withdraw(
        req.request_id, expect=S.HELD, reason="moved to another host"
    )
    assert dropped.never_claimed and dropped.withdrawn
    assert dropped.held_from is dropped.held_since is None
    assert ledger.claimed_request(req.anchor) is None
    assert [obs.request_id for obs in ledger.observations()] == [other.request_id]
    with pytest.raises(StaleStateError):
        ledger.withdraw(req.request_id, expect=S.HELD, reason="gone")


@pytest.mark.parametrize(
    "evidence",
    [
        {"grant_state": "pending"},
        {"note_state": "claimed"},
        {"gate_state": "closed"},
        {"launch_proc_id": "p"},
        {"launch_attempts": 1},
        {"worker_agent": "worker"},
        {"claim_source": "cli"},
        {"redo_change_id": "redo"},
        {"held_from": S.CLAIMED},
        {"cancel_seen_at": NOON.isoformat()},
        {"note_facts": "{}"},
    ],
)
def test_withdraw_rejects_changed_evidence(
    ledger: Ledger, evidence: dict[str, Any]
) -> None:
    req = _reserved(ledger)
    fields = {"gate_request_id": None, "held_from": S.DRAFTED, **evidence}
    _force(ledger, req.request_id, S.HELD, **fields)
    error = IllegalTransitionError if "cancel_seen_at" in evidence else StaleStateError
    with pytest.raises(error):
        ledger.withdraw(req.request_id, expect=S.HELD, reason="gone")
    assert ledger.observations()[0].request_id == req.request_id
    assert ledger.requests()[0].state is S.HELD


def test_legacy_drop_with_launch_evidence_still_needs_a_link(ledger: Ledger) -> None:
    req = _reserved(ledger)
    dropped = ledger.transition(
        req.request_id,
        expect=S.RESERVED,
        to=S.DROPPED,
        reason="task changed",
        bead_id="run-1",
    )
    assert dropped.never_claimed and not dropped.withdrawn
    assert ledger.claimed_request(req.anchor) is None
    ledger.annotate(req.request_id, expect=S.DROPPED, launch_proc_id="p")
    assert ledger.claimed_request(req.anchor) is not None


# --------------------------------------------------------------------------- #
# Requests follow a task that moved
# --------------------------------------------------------------------------- #

HOME = "done/bob_done.md#^fix-2"


def _home(block_id: str | None = "fix-2") -> AgentRequest:
    vault = FakeVault()
    (task,) = vault.add("done/bob_done.md", tagged("Fix", block_id=block_id))
    return vault.request_for_task(vault.locator("done/bob_done.md", task))


def _generations(ledger: Ledger) -> list[Request]:
    """Two runs of one task, the second a redo, and one of the task after it."""
    first = _reserved(ledger)
    _force(ledger, first.request_id, S.REVIEW, bead_id="sase-1", grant_state="granted")
    first = ledger.request(first.request_id) or first
    redo = ledger.reserve_redo(
        first, destination=DEST, visibility="private", fingerprint="f", change_id="c"
    ).request
    _force(ledger, redo.request_id, S.REVIEW, bead_id="sase-2")
    newest = _attach(ledger, supersedes=redo.request_id)
    return [ledger.request(row.request_id) or row for row in (first, redo, newest)]


def test_a_run_and_the_ones_before_it_move_to_the_tasks_new_place(
    ledger: Ledger,
) -> None:
    first, redo, newest = _generations(ledger)
    assert ledger.move_requests(redo, _home())
    for before in (first, redo):
        # The address changes, and nothing that a gate or a grant compares.
        assert ledger.request(before.request_id) == replace(
            before, anchor=HOME, block_id="fix-2", residence="done/bob_done.md"
        )
        assert ledger.request_for_digest(before.digest12) == ledger.request(
            before.request_id
        )
    assert ledger.request(newest.request_id) == newest
    assert ledger.current_request(newest.anchor) == newest
    assert ledger.previous(newest) is None
    moved = ledger.current_request(HOME)
    assert moved is not None and moved.request_id == redo.request_id
    previous = ledger.previous(moved)
    assert previous is not None and previous.request_id == first.request_id
    assert ledger.redo_chain(moved) == {"sase-1": first.external_ref}


def test_a_new_place_with_requests_changes_nothing(ledger: Ledger) -> None:
    rows = _generations(ledger)
    _attach(ledger, anchor=HOME, block_id="fix-2")
    observations = ledger.observations()
    assert not ledger.move_requests(rows[1], _home())
    assert [ledger.request(row.request_id) for row in rows] == rows
    assert ledger.observations() == observations


def test_a_move_forgets_only_the_tag_that_the_moved_run_had(ledger: Ledger) -> None:
    moved, other = _reserved(ledger), _reserved(ledger, "other")
    fresh = ledger.observe(ObservedLine(moved.anchor, 1, "bob.md", "fresh"))
    assert {obs.request_id for obs in ledger.observations(S.RESERVED)} == {
        moved.request_id,
        other.request_id,
    }
    assert ledger.move_requests(moved, _home())
    (kept,) = ledger.observations(S.RESERVED)
    assert kept.request_id == other.request_id
    assert ledger.observation(fresh.id) == fresh


def test_a_move_needs_a_block_id_and_the_run_where_it_was(ledger: Ledger) -> None:
    request = _reserved(ledger)
    with pytest.raises(LedgerError, match="block ID"):
        ledger.move_requests(request, _home(None))
    assert ledger.move_requests(request, _home())
    with pytest.raises(StaleStateError, match="no longer there"):
        ledger.move_requests(request, _home())
