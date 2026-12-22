"""``sase bob evidence relink``: backfill and repair stored evidence links.

An agent note's evidence items were resolved at harvest time, but notes that
predate host-resolved links (or were written while the resolver failed open)
still carry plain text. Relink re-resolves each note's stored
``evidence_items`` through the harvest-links helper
(:func:`bob_sase.evidence_links.links_for_answer`) and rewrites only the
renderer-owned link suffixes through ``bob agents relink``, which guards
every entry with the exact stored text (``expect``).

Relink never touches agent text, state, timeline, or evidence count: entries
carry ``{index, expect, link}`` and bob skips stale or out-of-range ones. A
second run over relinked notes reports no changes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol

from bob_sase.errors import BobSaseError
from bob_sase.evidence_links import (
    DEFAULT_CALL_TIMEOUT_SECONDS,
    links_for_answer,
)
from bob_sase.launch import read_agent_meta
from bob_sase.models import AgentNote, EvidenceLink, RelinkResult

#: Skip reason when neither the ledger nor an agent's artifacts name a key.
NO_PROJECT_KEY: Final = "no_project_key"
#: Skip reason when a note stores no evidence items at all.
NO_EVIDENCE: Final = "no_evidence"
#: Skip reason when the host resolver answered nothing usable.
RESOLVE_FAILED: Final = "resolve_failed"


class RelinkBob(Protocol):
    """The ``bob`` surface ``evidence relink`` reads and rewrites."""

    def list_agents(self) -> Any:
        """``bob agents list``: every agent note in the vault."""
        ...

    def show_agent(self, stem: str) -> AgentNote:
        """``bob agents show --agent <stem>``: one note's facts and evidence."""
        ...

    def relink(
        self, *, agent: str, entries: Sequence[Mapping[str, Any]]
    ) -> RelinkResult:
        """``bob agents relink``: rewrite only one note's evidence links."""
        ...


class RelinkSase(Protocol):
    """The host surface ``evidence relink`` resolves evidence through."""

    def resolve_evidence(
        self,
        project_key: str,
        items: Sequence[str],
        *,
        timeout: float,
    ) -> Mapping[str, Any] | None:
        """``sase artifact resolve``: host-verify evidence strings."""
        ...

    def agents(self) -> Sequence[Any]:
        """``sase agent list -j -a``: every agent this host can see."""
        ...


@dataclass(frozen=True)
class NoteRelink:
    """What relink did (or would do, dry-run) for one agent note."""

    stem: str
    status: str
    reason: str | None = None
    changed_indexes: tuple[int, ...] = ()
    skipped: tuple[int, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class RelinkReport:
    """The per-note outcome of one ``evidence relink`` run."""

    notes: tuple[NoteRelink, ...] = ()
    dry_run: bool = False
    raw_writes: int = 0

    @property
    def changed(self) -> tuple[NoteRelink, ...]:
        """Notes whose suffixes changed (or would change, dry-run)."""
        return tuple(note for note in self.notes if note.status == "changed")

    @property
    def ok(self) -> bool:
        """True when every targeted note was examined (skips are data)."""
        return True


def ledger_key_for_run(run: str, env: Mapping[str, str] | None) -> str | None:
    """The dispatch project key for a note's run, or ``None``.

    Read-only: opens the dispatch ledger without locking and looks the run
    (a dispatch note's run is its request ID) up. Anything missing or
    unreadable means "no ledger key", never an error.
    """
    if not run:
        return None
    import sqlite3

    from bob_sase.ledger import Ledger, schema_version
    from bob_sase.ledger.rows import ledger_path

    path = ledger_path(env)
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None)
    except sqlite3.Error:
        return None
    try:
        conn.row_factory = sqlite3.Row
        try:
            if schema_version(conn) < 1:
                return None
            ledger = Ledger(conn)
        except sqlite3.Error:
            return None
        try:
            request = ledger.request(run)
        except Exception:
            return None
        if request is None:
            return None
        key = request.destination.key
        return key if isinstance(key, str) and key else None
    finally:
        conn.close()


def project_key_for_note(
    note: AgentNote,
    *,
    ledger_lookup: Callable[[str], str | None],
    agents: Sequence[Any],
) -> tuple[str | None, str | None]:
    """The ``sase artifact resolve`` project key for one note.

    Returns ``(key, None)``, or ``(None, reason)`` when the note must be
    skipped. The ledger request for the note's run wins (dispatch notes);
    otherwise the ``project_file`` stem in the agent's ``agent_meta.json``
    names the key (manual binds). The note's display-name project is never
    a key.
    """
    if note.run:
        try:
            key = ledger_lookup(note.run)
        except Exception:
            key = None
        if isinstance(key, str) and key:
            return key, None
    agent = _matching_agent(note, agents)
    if agent is not None:
        key = _meta_key(agent.artifacts_dir)
        if key is not None:
            return key, None
    return None, NO_PROJECT_KEY


def wanted_entries(
    items: Sequence[str], answer: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """One ``{index, expect, link}`` relink entry per stored item string.

    ``link`` is the resolver's wanted suffix (or ``None`` to clear one);
    ``expect`` is the exact stored text bob must still hold. Only bob's
    renderer chooses the suffix label; the resolver's ``url``/``status``
    (plus the project label for ``linked_other``) travel through.
    """
    entries: list[dict[str, Any]] = []
    for index, (text, link) in enumerate(
        zip(items, links_for_answer(list(items), answer), strict=True)
    ):
        entries.append({"index": index, "expect": text, "link": _entry_link(link)})
    return entries


def _outage_pinned_indexes(
    stored: Mapping[int, EvidenceLink],
    answer: Mapping[str, Any],
) -> set[int]:
    """Indexes where a stored verified link survives an unverified answer.

    A checked ``missing`` still replaces the stored suffix; only
    ``unverified`` (the resolver could not check the repo) keeps the pinned
    ``linked`` or ``linked_other`` suffix.
    """
    by_index: dict[int, str | None] = {}
    raw_items = answer.get("items")
    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, Mapping):
                continue
            index = entry.get("index")
            if isinstance(index, bool) or not isinstance(index, int):
                continue
            status = entry.get("status")
            by_index.setdefault(index, status if isinstance(status, str) else None)
    pinned: set[int] = set()
    for index, have_entry in stored.items():
        if have_entry.status not in {"linked", "linked_other"}:
            continue
        if by_index.get(index) == "unverified":
            pinned.add(index)
    return pinned


def changed_indexes(
    items: Sequence[str],
    stored: Mapping[int, EvidenceLink],
    answer: Mapping[str, Any],
) -> list[int]:
    """The item indexes whose stored suffix differs from the wanted one."""
    pinned = _outage_pinned_indexes(stored, answer)
    changed: list[int] = []
    for index, (text, link) in enumerate(
        zip(items, links_for_answer(list(items), answer), strict=True)
    ):
        if index in pinned:
            continue
        _ = text
        want = _suffix_key(link)
        have_entry = stored.get(index)
        have = (
            None
            if have_entry is None
            else (have_entry.status, have_entry.url, have_entry.project)
        )
        if want != have:
            changed.append(index)
    return changed


def relink_notes(
    *,
    bob: RelinkBob,
    sase: RelinkSase | None,
    env: Mapping[str, str] | None,
    stems: Sequence[str] | None = None,
    dry_run: bool = False,
    timeout: float = DEFAULT_CALL_TIMEOUT_SECONDS,
    ledger_lookup: Callable[[str], str | None] | None = None,
) -> RelinkReport:
    """Re-resolve stored evidence and rewrite only link suffixes.

    ``stems`` names the notes (``None`` means every note ``list`` returns).
    With ``dry_run``, compute the per-note diff and write nothing. A note
    without a project key, without evidence, or with an unusable resolver
    answer is skipped with its reason; bob's own ``skipped[]`` (stale
    ``expect`` guards) is reported per note too. ``ledger_lookup`` overrides
    the read-only dispatch-ledger lookup (tests pass a stub).
    """
    wanted = {stem.strip() for stem in stems or () if stem.strip()}
    listed = bob.list_agents().agents
    if wanted:
        found = {note.stem for note in listed if note.stem in wanted}
        missing = sorted(wanted - found)
        if missing:
            raise BobSaseError(
                f"no agent note for {', '.join(missing)}",
                hint="list notes with `bob agents list` and pass a stem with -a",
            )
        listed = [note for note in listed if note.stem in wanted]
    try:
        agents: Sequence[Any] = list(sase.agents()) if sase is not None else []
    except Exception:
        agents = []
    lookup = (
        ledger_lookup
        if ledger_lookup is not None
        else (lambda run: ledger_key_for_run(run, env))
    )

    notes: list[NoteRelink] = []
    writes = 0
    for note in listed:
        notes.append(
            _relink_note(
                note,
                bob=bob,
                sase=sase,
                agents=agents,
                ledger_lookup=lookup,
                dry_run=dry_run,
                timeout=timeout,
            )
        )
        if notes[-1].status == "changed" and not dry_run:
            writes += 1
    return RelinkReport(notes=tuple(notes), dry_run=dry_run, raw_writes=writes)


def _relink_note(
    note: AgentNote,
    *,
    bob: RelinkBob,
    sase: RelinkSase | None,
    agents: Sequence[Any],
    ledger_lookup: Callable[[str], str | None],
    dry_run: bool,
    timeout: float,
) -> NoteRelink:
    """Examine (and, unless dry-run, relink) one agent note."""
    shown = bob.show_agent(note.stem)
    items = list(shown.evidence_items)
    if not items:
        return NoteRelink(stem=note.stem, status="skipped", reason=NO_EVIDENCE)
    key, reason = project_key_for_note(
        shown, ledger_lookup=ledger_lookup, agents=agents
    )
    if key is None:
        return NoteRelink(stem=note.stem, status="skipped", reason=reason)
    answer = _resolve(sase, key, items, timeout)
    if answer is None:
        return NoteRelink(stem=note.stem, status="skipped", reason=RESOLVE_FAILED)
    stored = {link.index: link for link in shown.evidence_links}
    changed = changed_indexes(items, stored, answer)
    if not changed:
        return NoteRelink(stem=note.stem, status="unchanged")
    if dry_run:
        return NoteRelink(
            stem=note.stem, status="changed", changed_indexes=tuple(changed)
        )
    pinned = _outage_pinned_indexes(stored, answer)
    entries = [
        entry
        for entry in wanted_entries(items, answer)
        if entry.get("index") not in pinned
    ]
    result = bob.relink(agent=note.stem, entries=entries)
    if not result.changed:
        return NoteRelink(
            stem=note.stem,
            status="unchanged",
            skipped=tuple(result.skipped),
            warnings=tuple(result.warnings),
        )
    return NoteRelink(
        stem=note.stem,
        status="changed",
        changed_indexes=tuple(changed),
        skipped=tuple(result.skipped),
        warnings=tuple(result.warnings),
    )


def _resolve(
    sase: RelinkSase | None,
    key: str,
    items: Sequence[str],
    timeout: float,
) -> Mapping[str, Any] | None:
    """One read-only resolver call, failing open to ``None``."""
    if sase is None:
        return None
    try:
        return sase.resolve_evidence(key, items, timeout=timeout)
    except Exception:
        return None


def _matching_agent(note: AgentNote, agents: Sequence[Any]) -> Any | None:
    """The ``sase agent list`` row for a note, preferring its run."""
    names = {name for name in (note.agent, note.stem) if name}
    candidates = [agent for agent in agents if agent.name in names]
    if not candidates:
        return None
    if note.run:
        for agent in candidates:
            if agent.run == note.run:
                return agent
    return max(candidates, key=lambda agent: (agent.run or "", agent.started_at or ""))


def _meta_key(artifacts_dir: object) -> str | None:
    """The project key ``agent_meta.json`` records, or ``None``.

    The display-name project stored on the note is never a key: only the
    ``project_file`` stem names the project ``sase artifact resolve`` needs.
    """
    if not isinstance(artifacts_dir, Path):
        return None
    project_file = read_agent_meta(artifacts_dir).get("project_file")
    if not isinstance(project_file, str) or not project_file.strip():
        return None
    return Path(project_file.strip()).stem or None


def _entry_link(link: dict[str, object] | None) -> dict[str, object] | None:
    """The relink entry payload for one wanted suffix, or ``None`` to clear."""
    if link is None:
        return None
    status = link.get("status")
    url = link.get("url")
    target = link.get("target")
    project = link.get("project")
    entry: dict[str, object] = {"status": status, "url": url}
    if isinstance(target, str) and target:
        entry["target"] = target
    if status == "linked_other" and isinstance(project, str) and project:
        entry["project"] = project
    return entry


def _suffix_key(link: dict[str, object] | None) -> tuple[str | None, ...] | None:
    """The stored-suffix identity of one wanted link.

    bob keeps the project label only for ``linked_other``; every other
    status stores ``(status, url, None)``, so the diff normalizes the same
    way or every linked item would look changed.
    """
    if link is None:
        return None
    status = link.get("status")
    url = link.get("url")
    project = link.get("project")
    if not isinstance(status, str) or not status:
        return None
    if not isinstance(url, str):
        url = None
    keep_project = (
        project
        if status == "linked_other" and isinstance(project, str) and project
        else None
    )
    return (status, url, keep_project)


__all__ = [
    "NO_EVIDENCE",
    "NO_PROJECT_KEY",
    "RESOLVE_FAILED",
    "NoteRelink",
    "RelinkBob",
    "RelinkReport",
    "RelinkSase",
    "changed_indexes",
    "ledger_key_for_run",
    "project_key_for_note",
    "relink_notes",
    "wanted_entries",
]
