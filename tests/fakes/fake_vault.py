"""An in-memory ``bob`` for intake tests: a tiny vault that answers like bob.

:class:`FakeVault` keeps task lines per note and answers the ``bob agents``
verbs the dispatch tick calls (``requests``, ``requests --task``, ``list``,
``anchor``, ``place``, ``refuse``, ``bind`` in claim mode, and ``update --origin
dispatch``) with the same identity rules bob-cli documents:

- ``intent_digest`` reads the task's own text, tag, lane, and Work Log, so a
  block ID, an agent link, or a refusal row never changes it (a claim does:
  it consumes the tag, raises the lane, and stamps a pickup); ``digest``
  reads them all;
- ``occurrence`` numbers identical lines (twins) in one note, in order;
- an id-less line's locator is ``path@hex8`` (``~N`` for the Nth twin);
- ``note_revision`` changes with any edit to the note;
- dispatch writes refuse with ``not_writer`` unless ``writer_ok``;
- a claim is keyed by its request: an exact retry writes nothing (and, like
  bob, never re-consumes a tag restored next to its link), another request
  for the same agent or the same request with another bead refuses with
  ``request_conflict``, and a stale ``expect`` digest exits 3;
- a dispatch update rewrites a claimed note's state and reason; one for
  another request is an older generation and changes nothing;
- with ``machines`` set, a task write refuses with ``wrong_machine`` unless the
  task's own machine is this host, while a dispatch update checks the claiming
  note's ``dispatch_host`` instead, so a claimed note outlives a moved task.

Every call is appended to :attr:`FakeVault.calls`, so tests can count vault
writes exactly.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from bob_sase.errors import BobCommandError
from bob_sase.models import (
    ACTIVE_AGENT_STATES,
    AgentList,
    AgentNote,
    AgentRequest,
    AnchorResult,
    BindResult,
    ImagePosition,
    MachineOwnership,
    MachinesRecord,
    PlaceResult,
    RefuseResult,
    RelinkResult,
    RequestAttachment,
    RequestImage,
    RequestsReport,
    TaskChanges,
    UpdateResult,
    VaultSync,
)

WRITE_VERBS = frozenset({"anchor", "place", "refuse", "claim", "update", "relink"})
#: The agents folder and year every fake agent link lives under.
AGENTS_DIR = "agents/2026"
#: What a note says about the changes to its task while there are none.
NO_CHANGES: Mapping[str, object] = {
    "task_changes_sent": None,
    "task_changes_at": None,
    "task_changes_read_at": None,
    "task_changes_state": None,
    "task_changes_missed": None,
    "task_changes_reason": None,
    "task_block_changed": None,
}
_IMAGE_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a4J8AAAAASUVORK5CYII="
)


#: What a note says about its run once a person has logged it.
LOG_KEYS = ("logged_at", "logged_state", "log_settled_at")


def _hex(text: str, n: int) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:n]


@dataclass
class Task:
    """One task line and the managed bits bob keeps under it."""

    title: str
    mode: str | None = "agent"
    lane: str = "ready"
    blocked_reason: str | None = None
    block_id: str | None = None
    links: list[str] = field(default_factory=list)
    row: str | None = None
    closed: bool = False
    flags: dict[str, bool] = field(default_factory=dict)
    #: Work Log pickup lines a claim stamped under the task.
    pickups: int = 0
    reqs: list[dict[str, Any]] = field(default_factory=list)
    notes: list[dict[str, Any]] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    mirror: dict[str, Any] | None = None
    #: Raw ``sase_block`` wire dict (``state``/``text``/``revision``/...).
    #: ``None`` records an absent block; the wire always includes the field.
    sase_block: dict[str, Any] | None = None
    #: Named machine from the block (``None`` uses the vault's default). ``auto`` is a
    #: machine that ``place`` has yet to pick.
    machine: str | None = None
    #: Raw ``todo_count``. ``None`` omits it, as a bob older than the field does.
    todo_count: Any = None
    #: Raw ``question`` facts. ``None`` omits them, as a bob older than question
    #: tasks does; ``answered()`` and ``UNANSWERED`` are the usual values.
    question: Any = None
    #: Raw ``waits_for`` verdicts, which only a vault with ``wait_labels`` reports. Set
    #: them with ``waits_on``. The links are part of the task's text, the verdicts not.
    waits_for: list[dict[str, Any]] = field(default_factory=list)
    #: Raise it with an edit that neither digest here reads by itself: bob's cover the
    #: whole task, and these only its first line.
    edits: int = 0
    #: The agents in the task's Agent Log, newest first, and those of them whose entry
    #: somebody deleted. Set them with ``FakeVault.file_run``.
    logged: list[str] = field(default_factory=list)
    lost_entries: set[str] = field(default_factory=set)

    @property
    def intent(self) -> str:
        edits = f"|{self.edits}" if self.edits else ""
        for wait in self.waits_for:
            edits += f"|{wait['label']} {wait['locator'] or wait['title']}"
        if self.machine == "auto":
            edits += "|@auto"
        return f"{self.title}|{self.mode}|{self.lane}|{self.pickups}{edits}"

    @property
    def full(self) -> str:
        return f"{self.intent}|{self.block_id}|{self.links}|{self.row}"


def mirror_fields(task: Task) -> dict[str, Any]:
    """The simple req/note/image subset used by the in-memory vault.

    Tests of richer anatomy pass explicit wire records in Task.mirror.
    """
    if task.mirror is not None:
        return task.mirror
    attachments = [
        {
            "n": n,
            "kind": "image",
            "status": "resolved",
            "path": path,
            "ext": path.rsplit(".", 1)[-1],
            "owners": [],
        }
        for n, path in enumerate(task.images, 1)
    ]
    rows: list[dict[str, Any]] = []

    def parts(text: str, owner: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for token in re.split(r"(!?\[\[.*?\]\]|!?\[.*?\]\(.*?\))", text):
            if not token:
                continue
            if token.startswith("!"):
                path = (
                    token[3:-2].split("|")[0]
                    if token.startswith("![[")
                    else token.split("](")[-1][:-1]
                )
                if path in task.images:
                    entry = attachments[task.images.index(path)]
                    entry["owners"].append(owner)
                    result.append({"t": "embed", "attachment": entry["n"]})
                    continue
            if token.startswith(("[[", "![[")):
                result.append(
                    {"t": "link", "display": "private", "target": {"kind": "note"}}
                )
            elif token.startswith("[") and "](" in token:
                result.append(
                    {"t": "url", "display": "web", "url": token.split("](")[1][:-1]}
                )
            else:
                result.append({"t": "text", "text": token})
        return result

    title = parts(task.title, "title")
    # Like bob, which counts what is still open as met once its task is done.
    reqs = [
        {**req, "state": "met"}
        if task.lane == "done" and req.get("state") == "pending"
        else req
        for req in task.reqs
    ]
    for role, items in (("req", reqs), ("note", task.notes)):
        parents: dict[int, str] = {}
        for n, item in enumerate(items, 1):
            row_id = f"r{len(rows) + 1}"
            depth = item.get("depth", 1)
            row = {
                "id": row_id,
                "role": role,
                "depth": depth,
                "parent": parents.get(depth - 1),
                "parts": parts(item["text"], row_id),
            }
            parents[depth] = row_id
            if role == "req":
                row.update(
                    req_n=n,
                    path=item.get("path", str(n)),
                    state=item.get("state", "pending"),
                )
            else:
                row.update(stamp=item.get("stamp"), signer=item.get("signer"))
            rows.append(row)
    # Tests specifying just images model a standalone embed note per file.
    for entry in attachments:
        if not entry["owners"]:
            row_id = f"r{len(rows) + 1}"
            entry["owners"].append(row_id)
            rows.append(
                {
                    "id": row_id,
                    "role": "note",
                    "depth": 1,
                    "parent": None,
                    "parts": [{"t": "embed", "attachment": entry["n"]}],
                }
            )
    return {
        "title_parts": title,
        "rows": rows,
        "attachments": attachments,
        "metadata": {"tags": []},
    }


class FakeVault:
    """A vault of notes (path -> task lines) and the bob verbs over it."""

    def __init__(
        self,
        *,
        project: str = "bob-cli",
        host: str = "athena",
        default_machine: str | None = "athena",
        machines: Sequence[str] = (),
        notes: dict[str, list[Task]] | None = None,
        chains: dict[str, list[dict[str, Any]]] | None = None,
        claims: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.host = host
        self.default_machine = default_machine
        self.machines = tuple(machines)
        self.notes: dict[str, list[Task]] = notes if notes is not None else {}
        self.chains: dict[str, list[dict[str, Any]]] = (
            chains if chains is not None else {}
        )
        self.writer_ok = True
        self.agent_states: list[str] = []
        self.calls: list[tuple[str, ...]] = []
        self.fail_next: dict[str, str] = {}
        #: The machine that ``place`` picks. ``None``: every one of them is excluded.
        self.pick: str | None = "athena"
        self.project = project
        self.image_bytes = _IMAGE_BYTES
        #: Per-index payloads so two-image tests can use distinct bytes.
        self.image_payloads: dict[int, bytes] = {}
        self.image_export = True
        #: False plays a bob whose requests help has no ``--mail``.
        self.mail_read = True
        #: False plays a bob whose agent notes have no ``task_changes_*`` keys.
        self.task_facts = True
        #: False plays a bob that knows nothing of logged runs.
        self.log_facts = True
        #: False plays a bob whose agent notes have no ``owner`` / ``owned`` keys.
        self.owner_facts = True
        #: True plays invalid machine routing (``owner`` and ``owned`` are null).
        self.invalid_routing = False
        #: False plays a bob whose update help has no ``--resume``.
        self.resumes = True
        #: False plays a bob that resumes failed runs only.
        self.resumes_coderless = True
        #: True plays a bob whose update help has ``--contributions-json``.
        self.shows_contributions = False
        #: Each card that went from an ended run back to work, and the agent it names.
        self.resumed: list[tuple[str, str]] = []
        #: Claimed agent notes by agent (bead) name: request, bead, and task.
        self.claims: dict[str, dict[str, Any]] = claims if claims is not None else {}
        #: Standalone agent notes for relink tests, by stem: full note rows
        #: with ``evidence_items`` (list of strings) and ``evidence_links``
        #: (index -> ``{status, url, label, project}``).
        self.agent_notes: dict[str, dict[str, Any]] = {}
        #: When True, a dispatch update reports a closed task lane (trip).
        self.closed_lane = False
        #: When the last successful vault sync began; None: bob cannot say.
        self.synced_at: datetime | None = None
        #: When a sync last brought in a change to an agent's task.
        self.news_at: datetime | None = None
        #: Like bob's ``relations.agent_wait_labels``: while there are any, every
        #: request says what it waits for, at schema version 4.
        self.wait_labels: tuple[str, ...] = ()
        #: Extra ``bob agents list`` rows (bind-refresh tests set origin).
        self.listed: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ #
    # Building the vault
    # ------------------------------------------------------------------ #

    def add(self, path: str, *tasks: Task, project: str | None = None) -> list[Task]:
        self.notes.setdefault(path, []).extend(tasks)
        stem = path.removesuffix(".md").rsplit("/", 1)[-1]
        self.chains[path] = [
            {
                "stem": stem,
                "path": path,
                "kind": "project",
                "project_name_aliases": [],
                "sase_project": project or self.project,
            }
        ]
        return list(tasks)

    def instruct(self, path: str, stem: str, value: dict[str, Any] | None) -> None:
        """Set ``agent_instructions`` on ``stem``, a note above ``path``'s tasks.

        A note the chain does not have yet is added at the root end. ``None`` takes
        the property away. Build ``value`` with ``told`` or ``untellable``.
        """
        chain = self.chains[path]
        entry = next((note for note in chain if note["stem"] == stem), None)
        if entry is None:
            entry = {"stem": stem, "path": f"{stem}.md", "kind": "area"}
            chain.append(entry)
        entry.pop("agent_instructions", None)
        if value is not None:
            entry["agent_instructions"] = value

    def task(self, path: str, index: int = 0) -> Task:
        return self.notes[path][index]

    def claimed_elsewhere(self, bead: str, visibility: str) -> None:
        """An agent note another machine's claim wrote, which no ledger here knows."""
        self.claims[bead] = {
            "request": f"elsewhere-{bead}",
            "bead": bead,
            "visibility": visibility,
        }

    def target(self, task: Task, display: str = "", **extra: Any) -> dict[str, Any]:
        """A resolved link to ``task``, for a relation target or an inline part."""
        path = next(path for path, tasks in self.notes.items() if task in tasks)
        chain = [entry["stem"] for entry in self.chains[path]]
        return {
            "display": display or chain[0],
            "kind": "task",
            "path": path,
            "stem": chain[0],
            "fragment_kind": "block",
            "locator": self.locator(path, task),
            "title": task.title,
            "lane": task.lane,
            "chain_stems": chain,
            "agent_stems": [link.rsplit("/", 1)[-1] for link in task.links],
            "mail": False,
        } | extra

    def writes(self) -> list[tuple[str, ...]]:
        return [call for call in self.calls if call[0] in WRITE_VERBS]

    # ------------------------------------------------------------------ #
    # Identity
    # ------------------------------------------------------------------ #

    def revision(self, path: str) -> str:
        return _hex("\n".join(task.full for task in self.notes[path]), 16)

    def occurrence(self, path: str, task: Task) -> int:
        twins = [t for t in self.notes[path] if t.intent == task.intent]
        return next(i for i, t in enumerate(twins) if t is task)

    def locator(self, path: str, task: Task) -> str:
        if task.block_id:
            return f"{path}#^{task.block_id}"
        n = self.occurrence(path, task)
        key = f"{path}@{_hex(task.intent, 8)}"
        return key if n == 0 else f"{key}~{n + 1}"

    def resolve(self, locator: str) -> tuple[str, Task]:
        locator = self._keyed(locator)
        for path, tasks in self.notes.items():
            for task in tasks:
                if self.locator(path, task) == locator:
                    return path, task
        raise self._error("requests", "task_not_found", f"no task {locator}")

    def _keyed(self, locator: str) -> str:
        """``[[note#^id]]`` as ``path#^id``, for the live note of that name if any."""
        if not locator.startswith("[["):
            return locator
        note, _, block = locator[2:-2].partition("#^")
        paths = [path for path in self.notes if path.rsplit("/", 1)[-1] == f"{note}.md"]
        paths.sort(key=lambda path: path.startswith("done/"))
        return f"{paths[0]}#^{block}" if paths else locator

    def archive(self, task: Task) -> str:
        """Move a task to its note's ``done/`` archive. Links to it follow by hand."""
        path = next(path for path, tasks in self.notes.items() if task in tasks)
        home = self.chains[path][0].get("sase_project")
        self.notes[path].remove(task)
        new = f"done/{path.removesuffix('.md')}_done.md"
        self.add(new, task, project=home)
        return self.locator(new, task)

    def record(self, path: str, task: Task) -> dict[str, Any]:
        intent = _hex(task.intent, 12)
        digest = (
            intent
            if not (task.block_id or task.links or task.row)
            else _hex(task.full, 12)
        )
        wire: dict[str, Any] = {
            "locator": self.locator(path, task),
            "block_id": task.block_id,
            "residence": path,
            "line": 1 + self.notes[path].index(task),
            "digest": digest,
            "occurrence": self.occurrence(path, task),
            "note_revision": self.revision(path),
            "intent_digest": intent,
            "lane": "done" if task.closed else task.lane,
            "status_symbol": " ",
            "blocked_reason": task.blocked_reason,
            "eligible": not task.closed
            and task.lane in ("ready", "next", "in_progress"),
            "mode": task.mode,
            "parent_chain": self.chains[path],
            "snapshot": {
                "title": task.title,
                "reqs": task.reqs,
                "notes": task.notes,
                "images": task.images,
                **mirror_fields(task),
            },
            "flags": {"gmail": False, "recurring": False, "prj_line": False}
            | task.flags,
            "agent_links": [{"target": link} for link in task.links],
        }
        wire["sase_block"] = (
            task.sase_block if task.sase_block is not None else absent_block()
        )
        wire["machine"] = self._ownership(task).to_json()
        if task.todo_count is not None:
            wire["todo_count"] = task.todo_count
        if task.question is not None:
            wire["question"] = task.question
        if self.wait_labels:
            wire["waits_for"] = task.waits_for
        if self.log_facts:
            wire["logged_runs"] = self._logged_runs(task)
        return wire

    @property
    def requests_version(self) -> int:
        return 4 if self.wait_labels else 3

    def machines_record(self) -> MachinesRecord:
        return MachinesRecord(
            current_host=self.host,
            default=self.default_machine,
            configured=self.machines,
        )

    def _ownership(self, task: Task) -> MachineOwnership:
        """Match bob-cli ``MachineRouting.for_block``."""
        named = task.machine
        source = "block" if named else "default"
        name = named or self.default_machine
        configured = self.machines
        machines_are_set = bool(configured)
        if named is not None:
            known = named in configured
        else:
            known = bool(self.default_machine) and (
                not machines_are_set or self.default_machine in configured
            )
        owner = named if named is not None and known else self.default_machine
        owned = owner == self.host
        return MachineOwnership(
            name=name,
            source=source,
            known=known,
            owner=owner,
            owned=owned,
            auto=named == "auto",
        )

    # ------------------------------------------------------------------ #
    # The bob verbs
    # ------------------------------------------------------------------ #

    def requests(self) -> RequestsReport:
        """The open tagged tasks, as bob lists them: no done or canceled ones."""
        self.calls.append(("requests",))
        records = [
            self.record(path, task)
            for path, tasks in self.notes.items()
            for task in tasks
            if task.mode is not None
            and not task.closed
            and task.lane not in ("done", "cancelled")
        ]
        machines = self.machines_record()
        report = RequestsReport.from_json(
            {
                "requests": records,
                "machines": machines.to_json(),
                "agent_wait_labels": list(self.wait_labels),
            },
            self.requests_version,
        )
        return replace(
            report, requests=tuple(map(self._with_mail_capability, report.requests))
        )

    def request_for_task(self, locator: str) -> AgentRequest:
        self.calls.append(("requests", "--task", locator))
        path, task = self.resolve(locator)
        return self._with_mail_capability(
            AgentRequest.from_json(
                self.record(path, task),
                schema_version=self.requests_version,
                machines=self.machines_record(),
            )
        )

    def _with_mail_capability(self, request: AgentRequest) -> AgentRequest:
        """Mark a Gmail Task the way ``BobClient`` does."""
        return replace(request, mail_readable=request.flags.gmail and self.mail_read)

    def image_export_available(self) -> bool:
        return self.image_export

    def request_image(self, locator: str, *, expect: str, index: int) -> RequestImage:
        """Return one deterministic synthetic image for dispatch tests.

        Like bob, it serves no file of a task in ``done/``, though it reads the task.
        """
        import hashlib

        self.calls.append(
            (
                "requests",
                "--task",
                locator,
                "--image-index",
                str(index),
                "--expect",
                expect,
            )
        )
        path, task = self.resolve(locator)
        if path.startswith("done/"):
            raise self._error("requests", "task_not_found", f"no task {locator}")
        if index < 1 or index > len(task.images):
            raise self._error("requests", "invalid_image_index", "invalid image index")
        payload = self.image_payloads.get(index, self.image_bytes)
        return RequestImage(
            index=index,
            size=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            data=payload,
            positions=(ImagePosition("title", 1, 1),),
            note=path,
        )

    def request_for_note_line(self, note: str, line: int) -> AgentRequest:
        self.calls.append(("requests", "--note", note, "--line", str(line)))
        tasks = self.notes.get(note)
        if not tasks or line < 1 or line > len(tasks):
            raise self._error("requests", "task_not_found", f"no task {note}:{line}")
        return AgentRequest.from_json(
            self.record(note, tasks[line - 1]),
            schema_version=self.requests_version,
            machines=self.machines_record(),
        )

    def add_agent_note(
        self,
        stem: str,
        *,
        state: str = "done",
        origin: str = "dispatch",
        run: str | None = None,
        agent: str | None = None,
        task: str | None = None,
        project: str | None = None,
        evidence_items: Sequence[str] = (),
        evidence_links: Sequence[dict[str, Any]] = (),
    ) -> dict[str, Any]:
        """Plant a standalone agent note with stored evidence for relink."""
        row: dict[str, Any] = {
            "stem": stem,
            "state": state,
            "origin": origin,
            "run": run if run is not None else f"{stem}-run",
            "agent": agent if agent is not None else stem,
            "task": task,
            "project": project,
            "evidence_items": list(evidence_items),
            "evidence_links": {
                int(link["index"]): dict(link) for link in evidence_links
            },
        }
        self.agent_notes[stem] = row
        return row

    def show_agent(self, stem: str) -> AgentNote:
        """``bob agents show --agent <stem>``: one note's facts and evidence.

        Only this gives a claimed note's ``ended_at``; ``bob agents list`` does not.
        """
        self.calls.append(("show", stem))
        row = self.agent_notes.get(stem)
        claimed = self.claims.get(stem)
        if row is None and claimed is not None:
            return AgentNote.from_json(
                {
                    "stem": stem,
                    "state": claimed.get("state", "claimed"),
                    "reason": claimed.get("reason") or None,
                    "origin": "dispatch",
                    "bead": claimed.get("bead", stem),
                    "request": claimed["request"],
                    "task": claimed.get("task"),
                    "ended_at": claimed.get("ended_at"),
                    "visibility": claimed.get("visibility"),
                    **self._returned(claimed),
                    **{key: claimed.get(key) for key in LOG_KEYS if self.log_facts},
                    **self._owner_fields(claimed),
                },
                "agent_note",
            )
        if row is None:
            raise self._error("show", "agent_note_missing", f"no agent note {stem}")
        return AgentNote.from_json(
            {
                "stem": row["stem"],
                "state": row["state"],
                "origin": row.get("origin"),
                "run": row.get("run"),
                "agent": row.get("agent"),
                "task": row.get("task"),
                "project": row.get("project"),
                "evidence_items": list(row.get("evidence_items", [])),
                "evidence_links": [
                    {
                        "index": index,
                        "status": link.get("status"),
                        "url": link.get("url"),
                        "label": link.get("label"),
                        "project": link.get("project"),
                    }
                    for index, link in sorted(row.get("evidence_links", {}).items())
                ],
                **self._owner_fields(row),
            },
            "agent_note",
        )

    def relink(
        self, *, agent: str, entries: Sequence[Mapping[str, Any]]
    ) -> RelinkResult:
        """``bob agents relink``: rewrite only one note's evidence links.

        Every entry carries the exact stored ``expect`` text; stale,
        out-of-range, or repeated indexes are skipped, like bob-cli. A replay
        with the same links is a byte-identical no-op.
        """
        entries = list(entries)
        self.calls.append(("relink", agent, str(len(entries))))
        row = self.agent_notes.get(agent)
        if row is None:
            raise self._error("relink", "agent_note_missing", f"no agent note {agent}")
        items: list[str] = list(row.get("evidence_items", []))
        before = {index: dict(link) for index, link in row["evidence_links"].items()}
        skipped: list[int] = []
        seen: set[int] = set()
        for entry in entries:
            mapping = entry if isinstance(entry, Mapping) else {}
            index = mapping.get("index")
            expect = mapping.get("expect")
            if (
                isinstance(index, bool)
                or not isinstance(index, int)
                or index in seen
                or not isinstance(expect, str)
                or index < 0
                or index >= len(items)
                or items[index] != expect
            ):
                if isinstance(index, int) and not isinstance(index, bool):
                    skipped.append(index)
                continue
            seen.add(index)
            link = mapping.get("link")
            if link is None:
                row["evidence_links"].pop(index, None)
            elif isinstance(link, Mapping):
                row["evidence_links"][index] = {
                    "index": index,
                    "status": link.get("status"),
                    "url": link.get("url"),
                    "label": link.get("label"),
                    "project": link.get("project"),
                }
            else:
                skipped.append(index)
        changed = row["evidence_links"] != before
        return RelinkResult.from_json(
            {
                "changed": changed,
                "skipped": skipped,
                "warnings": [],
                "path": f"agents/2026/{agent}.md",
            },
            1,
        )

    def vault_sync(self) -> VaultSync:
        self.calls.append(("vault-sync", "status"))
        return VaultSync(began_at=self.synced_at, agent_tasks_at=self.news_at)

    def vault_synced_at(self) -> datetime | None:
        return self.vault_sync().began_at

    def list_agents(self) -> AgentList:
        self.calls.append(("list",))
        agents = list(self.listed)
        for stem, row in self.agent_notes.items():
            agents.append(
                {
                    "stem": stem,
                    "state": row.get("state", "done"),
                    "origin": row.get("origin"),
                    "run": row.get("run"),
                    "agent": row.get("agent"),
                    "task": row.get("task"),
                    "project": row.get("project"),
                    **self._owner_fields(row),
                }
            )
        agents.extend(
            {"stem": f"note-{i}", "state": state, **self._owner_fields({})}
            for i, state in enumerate(self.agent_states)
        )
        for stem, note in self.claims.items():
            row: dict[str, object] = {
                "stem": stem,
                "state": note.get("state", "claimed"),
                "origin": "dispatch",
                "request": note.get("request"),
                "bead": note.get("bead", stem),
                "run": note.get("request"),
            }
            for key in (
                "size",
                "visibility",
                "next",
                "change_request",
                "project",
                "task",
                "reason",
                "progress",
                "report_artifact",
                "gate_id",
                "for_bead",
                "for_bead_state",
                "mode",
                "state_since",
                *(LOG_KEYS if self.log_facts else ()),
            ):
                if note.get(key) is not None:
                    row[key] = note[key]
            if self.task_facts:
                row |= {**NO_CHANGES, **note.get("task_changes", {})}
            row |= self._owner_fields(note)
            agents.append(row)
        return AgentList.from_json({"agents": agents}, 1)

    def agents_update_help(self) -> str | None:
        """Supports bead outcomes. Tests inject GatewaySupport for gate IDs."""
        # Both versions of the help say "declined" elsewhere, and bob wraps its lines.
        runs = "a failed run"
        if self.resumes_coderless:
            runs += ", or one declined\n          without an outcome,"
        resume = f"--resume <AGENT>\n          Resume {runs} to an active state"
        return (
            f"{resume if self.resumes else ''}\n"
            "--outcome <OUTCOME>\n          done, partial, or declined\n"
            "--reason <REASON>\n          Why it failed or declined without words\n"
            f"{'--contributions-json <FILE>' if self.shows_contributions else ''}\n"
            "--for-bead <ID>\n--for-bead-state <STATE>\n"
            "[possible values: closed, closed_elsewhere, open, working]"
        )

    def set_note_state(self, agent: str, state: str, reason: str = "") -> None:
        """Move a claimed note to ``state`` (accept, drop, review, ...)."""
        note = self.claims.get(agent)
        if note is None:
            self.claims[agent] = {
                "request": agent,
                "bead": agent,
                "task": agent,
                "state": state,
                "reason": reason,
            }
            return
        note["state"] = state
        note["reason"] = reason

    def log_run(self, agent: str, at: str = "2026-12-24T17:30:00+00:00") -> None:
        """``bob agents drop --log``: a person files the run. Its state stays."""
        note = self.claims[agent]
        note["logged_at"] = at
        note["logged_state"] = note.get("state", "claimed")

    def owns_note(self, note: AgentNote) -> bool:
        if note.owned is not None:
            return note.owned
        self.calls.append(("owns", note.stem, note.request or ""))
        self._injected("owns")
        if self.invalid_routing:
            raise self._error("update", "invalid_machines", "invalid routing")
        try:
            self._writer("update")
            self._note_writer("update", self.claims[note.stem])
        except BobCommandError as exc:
            if exc.error_code in ("wrong_machine", "not_writer"):
                return False
            raise
        return True

    def file_run(
        self, task: Task, agent: str, *, settled: bool = True, **facts: Any
    ) -> dict[str, Any]:
        """All of ``bob agents drop --log``: the run leaves the line for the log.

        A ``settled`` run has its owner's stamp, too. ``facts`` change its note.
        """
        note = self.claims.setdefault(agent, {"request": f"run-{agent}", "bead": agent})
        self.log_run(agent)
        note |= facts
        if settled:
            note["log_settled_at"] = "2026-12-24T18:00:00+00:00"
        link = f"{AGENTS_DIR}/{agent}"
        if link in task.links:
            task.links.remove(link)
        task.logged.insert(0, agent)
        return note

    @staticmethod
    def _returned(note: Mapping[str, Any]) -> dict[str, Any]:
        """What the run of a claimed note returned, as ``show`` reports it."""
        said = note.get("returned") or {}
        evidence = said.get("evidence")
        items = evidence if isinstance(evidence, list) else []
        texts = [item if isinstance(item, str) else item["text"] for item in items]
        return {
            "outcome": said.get("outcome"),
            "summary": said.get("summary"),
            "verify": said.get("verify"),
            "evidence_items": texts,
            "evidence_links": [
                {"index": index, **item["link"]}
                for index, item in enumerate(items)
                if isinstance(item, Mapping) and item.get("link")
            ],
        }

    def _logged_runs(self, task: Task) -> list[dict[str, Any]]:
        """The task's ``logged_runs[]``, newest first."""
        runs = []
        for agent in task.logged:
            note = self.claims[agent]
            said = note.get("returned") or {}
            runs.append(
                {
                    "stem": agent,
                    "path": f"{AGENTS_DIR}/{agent}.md",
                    "agent": agent,
                    "bead": note.get("bead"),
                    "project": note.get("project"),
                    "visibility": note.get("visibility"),
                    "owner": note.get("dispatch_host") or self.default_machine,
                    "logged_at": note["logged_at"],
                    "log_settled_at": note.get("log_settled_at"),
                    "state": note.get("state", "claimed"),
                    "logged_state": note["logged_state"],
                    "outcome": said.get("outcome"),
                    "summary": said.get("summary"),
                    "verify": said.get("verify"),
                    "evidence": [
                        {"text": item, "link": None} if isinstance(item, str) else item
                        for item in said.get("evidence") or ()
                    ],
                    "entry": agent not in task.lost_entries,
                }
            )
        return runs

    def set_change_request(self, agent: str, change_id: str, feedback: str) -> None:
        """Record a redo change request on a claimed note."""
        note = self.claims.setdefault(
            agent, {"request": agent, "bead": agent, "task": agent}
        )
        note["change_request"] = {
            "id": change_id,
            "requested_at": "2026-12-16T00:00:00Z",
            "feedback": feedback,
        }

    def clear_change_request(self, agent: str) -> None:
        note = self.claims.get(agent)
        if note is not None:
            note.pop("change_request", None)

    def update(
        self,
        *,
        agent: str,
        run: str,
        state: str | None = None,
        outcome: str | None = None,
        summary: str | None = None,
        verify: str | None = None,
        evidence: object | None = None,
        event: str | None = None,
    ) -> UpdateResult:
        """``bob agents update`` for a manual bind (harvest bind-refresh)."""
        self.calls.append(("update", agent, run, state or "", event or ""))
        data = {
            "changed": True,
            "state": state or "running",
            "state_before": "running",
            "agent_note": {
                "stem": agent,
                "state": state or "running",
                **self._owner_fields({}),
            },
        }
        return UpdateResult.from_json(data, 1)

    def anchor(
        self, *, task: str, intent_digest: str, note_revision: str, occurrence: int
    ) -> AnchorResult:
        self.calls.append(
            ("anchor", task, intent_digest, note_revision, str(occurrence))
        )
        self._writer("anchor")
        self._injected("anchor")
        path, found = self._resolve_for_anchor(task, intent_digest, occurrence)
        self._writer("anchor", found)
        if found.closed:
            raise self._error("anchor", "task_closed", "closed")
        if _hex(found.intent, 12) != intent_digest:
            raise self._error("anchor", "digest_mismatch", "changed", exit=3)
        minted = found.block_id is None
        if minted:
            found.block_id = self._mint(path, found)
        data = {
            "changed": minted,
            "locator": self.locator(path, found),
            "block_id": found.block_id,
            "block_id_minted": minted,
            "digest": self.record(path, found)["digest"],
            "path": path,
            "intent_digest": intent_digest,
            "note_revision": self.revision(path),
        }
        return AnchorResult.from_json(data, 1)

    def place(self, *, task: str, intent_digest: str) -> PlaceResult:
        self.calls.append(("place", task, intent_digest))
        self._writer("place")
        self._injected("place")
        path, found = self.resolve(task)
        self._writer("place", found)
        changed = found.machine == "auto"
        if changed:
            if _hex(found.intent, 12) != intent_digest:
                raise self._error("place", "digest_mismatch", "changed", exit=3)
            held = any(wait["state"] != "finished" for wait in found.waits_for)
            if held or found.lane == "blocked" or found.mode is None:
                raise self._error("place", "task_held", "held")
            if self.pick is None:
                raise self._error("place", "capacity_pacing_excluded", "excluded")
            found.machine = self.pick
        assert found.machine is not None
        data = {
            "changed": changed,
            "queued": False,
            "locator": self.locator(path, found),
            "machine": found.machine,
            "intent_digest": _hex(found.intent, 12),
        }
        return PlaceResult.from_json(data, 1)

    def refuse(
        self,
        *,
        task: str,
        reason: str | None = None,
        fix: str | None = None,
        clear: bool = False,
    ) -> RefuseResult:
        self.calls.append(("refuse", task, "clear" if clear else f"{reason} · {fix}"))
        self._writer("refuse")
        self._injected("refuse")
        path, found = self.resolve(task)
        self._writer("refuse", found)
        if found.closed:
            raise self._error("refuse", "task_closed", "closed")
        row = None if clear else f"⚠️ AGENT: {reason} · {fix}"
        if row == found.row:
            action = "unchanged"
        elif row is None:
            action = "cleared"
        else:
            action = "replaced" if found.row else "added"
        found.row = row
        data = {
            "changed": action != "unchanged",
            "action": action,
            "locator": self.locator(path, found),
            "row": row,
            "intent_digest": _hex(found.intent, 12),
        }
        return RefuseResult.from_json(data, 1)

    def claim(
        self,
        *,
        task: str,
        bead: str,
        request: str,
        expect: str | None = None,
        project: str | None = None,
        mode: str | None = None,
        size: str | None = None,
        visibility: str | None = None,
        supersedes: str | None = None,
    ) -> BindResult:
        """``bob agents bind`` in claim mode, keyed by its request."""
        self.calls.append(("claim", task, bead, request, expect or ""))
        self._writer("bind")
        self._injected("claim")
        path, found = self.resolve(task)
        self._writer("bind", found)
        if found.closed:
            raise self._error("bind", "task_closed", "closed")
        if expect is not None and expect != self.record(path, found)["digest"]:
            raise self._error("bind", "digest_mismatch", "changed", exit=3)
        prior = self.claims.get(bead)
        if prior is not None and prior["request"] != request:
            raise self._error("bind", "request_conflict", "another request")
        if any(
            note["request"] == request and name != bead
            for name, note in self.claims.items()
        ):
            raise self._error("bind", "request_conflict", "another bead")
        link = f"{AGENTS_DIR}/{bead}"
        if (
            supersedes is not None
            and f"{AGENTS_DIR}/{supersedes}" not in found.links
            and not (prior is not None and link in found.links)
        ):
            raise self._error("bind", "request_conflict", "missing superseded link")
        consumed: list[str] = []
        if link not in found.links:
            if found.mode is not None:
                consumed.append(f"#{found.mode}")
            found.mode = None
            found.links.append(link)
            if found.lane in ("ready", "next"):
                found.lane = "in_progress"
            found.pickups += 1
        if found.block_id is None:
            found.block_id = self._mint(path, found)
        created = prior is None
        if created:
            self.claims[bead] = {
                "request": request,
                "bead": bead,
                "task": task,
                "project": project,
                "mode": mode,
                "size": size,
                "visibility": visibility,
                "dispatch_host": self.host,
            }
        else:
            if size is not None:
                prior["size"] = size
            if visibility is not None:
                prior["visibility"] = visibility
        if supersedes is not None:
            prev = self.claims.get(supersedes)
            if prev is not None:
                prev["next"] = bead
            old_link = f"{AGENTS_DIR}/{supersedes}"
            if old_link in found.links:
                found.links.remove(old_link)
            if link not in found.links:
                found.links.append(link)
                consumed.append(f"supersedes {supersedes}")
        data = {
            "changed": created or bool(consumed),
            "task": self.locator(path, found),
            "block_id": found.block_id,
            "link": f"[[{link}|🤖 {bead}]]",
            "note_created": created,
            "consumed_tags": consumed,
            "agent_note": {
                "stem": bead,
                "state": "claimed",
                "origin": "dispatch",
                "request": request,
                "bead": bead,
                "run": request,
                "project": project,
                "mode": mode,
                **self._owner_fields(self.claims[bead]),
            },
        }
        return BindResult.from_json(data, 1)

    def dispatch_update(
        self,
        *,
        agent: str,
        request: str,
        state: str,
        reason: str | None = None,
        observed_at: str | None = None,
        host: str | None = None,
        launched_at: str | None = None,
        ended_at: str | None = None,
        model: str | None = None,
        host_outcome: str | None = None,
        host_commits: str | None = None,
        host_artifacts: str | None = None,
        outcome: str | None = None,
        summary: str | None = None,
        verify: str | None = None,
        evidence: object | None = None,
        contributions: Mapping[str, object] | None = None,
        size: str | None = None,
        visibility: str | None = None,
        progress: str | None = None,
        report_artifact: str | None = None,
        gate_id: str | None = None,
        for_bead: str | None = None,
        for_bead_state: str | None = None,
        log_settled: bool = False,
        resume: str | None = None,
    ) -> UpdateResult:
        """``bob agents update --origin dispatch`` on a claimed note."""
        facts = {
            "observed_at": observed_at,
            "host": host,
            "launched_at": launched_at,
            "ended_at": ended_at,
            "model": model,
            "host_outcome": host_outcome,
            "host_commits": host_commits,
            "host_artifacts": host_artifacts,
        }
        returning = {
            "outcome": outcome,
            "summary": summary,
            "verify": verify,
            "evidence": evidence,
        }
        self.calls.append(("update", agent, request, state, reason or ""))
        self._writer("update")
        self._injected("update")
        note = self.claims.get(agent)
        if note is None:
            raise self._error("update", "agent_note_missing", "no agent note")
        self._note_writer("update", note)
        before = (note.get("state", "claimed"), note.get("reason", ""))
        older = note["request"] != request
        if contributions is not None:
            self._contributions(note, contributions, older=older)
        if not older:
            self._check_resume(agent, note, state, resume)
        if log_settled and not older:
            if "logged_at" not in note:
                raise self._error("update", "invalid_value", "the note is not logged")
            note.setdefault("log_settled_at", "2026-12-24T18:00:00+00:00")
        recorded = {key: value for key, value in returning.items() if value is not None}
        sparse: dict[str, Any] = {
            key: value
            for key, value in (("size", size), ("visibility", visibility))
            if value is not None
        }
        if progress is not None:
            sparse["progress"] = progress or None
        if report_artifact is not None:
            sparse["report_artifact"] = report_artifact or None
        if gate_id is not None:
            sparse["gate_id"] = gate_id or None
        if for_bead is not None:
            sparse["for_bead"] = for_bead or None
        if for_bead_state is not None:
            sparse["for_bead_state"] = for_bead_state or None
        changed = not older and (
            before != (state, reason or "")
            or bool(recorded)
            or any(facts.values())
            or any(note.get(key) != value for key, value in sparse.items())
        )
        if not older:
            note["state"], note["reason"] = state, reason or ""
            saved_facts = dict(note.get("facts") or {})
            if resume is not None and before[0] in ("failed", "declined"):
                self.resumed.append((agent, resume))
                note["returned"] = {}
                for key in ("ended_at", "host_outcome", "host_commits"):
                    saved_facts.pop(key, None)
                saved_facts.pop("host_artifacts", None)
            saved_facts.update({key: value for key, value in facts.items() if value})
            note["facts"] = saved_facts
            note["return"] = recorded
            # The note keeps what an update leaves out.
            note["returned"] = {**(note.get("returned") or {}), **recorded}
            for key, value in sparse.items():
                if value is None:
                    note.pop(key, None)
                else:
                    note[key] = value
        agent_note: dict[str, Any] = {
            "stem": agent,
            "state": note.get("state", "claimed"),
            "origin": "dispatch",
            "request": note["request"],
            "bead": agent,
            "run": note["request"],
            **self._owner_fields(note),
        }
        if note.get("progress") is not None:
            agent_note["progress"] = note["progress"]
        if note.get("report_artifact") is not None:
            agent_note["report_artifact"] = note["report_artifact"]
        if note.get("gate_id") is not None:
            agent_note["gate_id"] = note["gate_id"]
        data: dict[str, Any] = {
            "changed": changed,
            "state": note.get("state", "claimed"),
            "state_before": before[0],
            "stale_run": older,
            "agent_note": agent_note,
        }
        if getattr(self, "closed_lane", False):
            data["lane"] = "done"
        return UpdateResult.from_json(data, 1)

    def _check_resume(
        self, agent: str, note: dict[str, Any], state: str, resume: str | None
    ) -> None:
        """bob never moves a failed run back to work, unless an update resumes it."""
        before = note.get("state", "claimed")
        if resume is None:
            if before in ("failed", "declined") and state in ACTIVE_AGENT_STATES:
                raise self._error("update", "state_regression", "the run has ended")
            return
        if not self.resumes:
            message = "unexpected argument '--resume' found"
            raise self._error("update", "usage", message)
        if "logged_at" in note:
            raise self._error("update", "run_logged", "the run was logged")
        if note.get("next"):
            raise self._error("update", "state_conflict", "the run was replaced")
        if before == "declined" and self.resumes_coderless:
            if "outcome" not in (note.get("returned") or {}):
                return
            raise self._error("update", "state_conflict", "the agent declined the task")
        if before != "failed" and (agent, resume) not in self.resumed:
            raise self._error("update", "state_conflict", f"the note is {before}")

    def _contributions(
        self, note: dict[str, Any], said: Mapping[str, object], *, older: bool
    ) -> None:
        if not self.shows_contributions:
            message = "unexpected argument '--contributions-json' found"
            raise self._error("update", "usage", message)
        self._injected("contributions")
        if not older:
            note["contributions"] = json.loads(json.dumps(said))

    def record_contributions(
        self, *, agent: str, request: str, contributions: Mapping[str, object]
    ) -> UpdateResult:
        """What the other agents of a swarm did, alone. The state stays as it is."""
        self.calls.append(("contributions", agent, request))
        self._writer("update")
        note = self.claims.get(agent)
        if note is None:
            raise self._error("update", "agent_note_missing", "no agent note")
        self._note_writer("update", note)
        older = note["request"] != request
        self._contributions(note, contributions, older=older)
        state = note.get("state", "claimed")
        data = {"changed": not older, "state": state, "stale_run": older}
        data["agent_note"] = {"stem": agent, "state": state, "request": request}
        return UpdateResult.from_json(data, 1)

    def record_task_changes(
        self, *, agent: str, request: str, changes: TaskChanges
    ) -> UpdateResult:
        """The same for the changes to a task alone. It leaves the state as it is."""
        self.calls.append(("task_changes", agent, request, changes.state or ""))
        self._writer("update")
        if not self.task_facts:
            message = "unexpected argument '--task-changes-sent' found"
            raise self._error("update", "usage", message)
        if changes.reason and changes.state not in ("blocked", "missed"):
            raise self._error("update", "invalid_argument", "a reason needs a state")
        self._injected("task_changes")
        note = self.claims.get(agent)
        if note is None:
            raise self._error("update", "agent_note_missing", "no agent note")
        self._note_writer("update", note)
        older = note["request"] != request
        values = {
            "task_changes_sent": changes.sent,
            "task_changes_at": changes.at,
            "task_changes_read_at": changes.read_at,
            "task_changes_state": changes.state,
            "task_changes_missed": changes.missed,
            "task_changes_reason": changes.reason,
            "task_block_changed": changes.block_changed,
        }
        said = {key: value for key, value in values.items() if value}
        changed = not older and note.get("task_changes", {}) != said
        if changed:
            note["task_changes"] = said
        state = note.get("state", "claimed")
        data = {
            "changed": changed,
            "state": state,
            "state_before": state,
            "stale_run": older,
            "agent_note": {
                "stem": agent,
                "state": state,
                "request": note["request"],
                **self._owner_fields(note),
            },
        }
        return UpdateResult.from_json(data, 1)

    def note(self, agent: str) -> tuple[str, str]:
        """A claimed note's (state, reason)."""
        note = self.claims[agent]
        return note.get("state", "claimed"), note.get("reason", "")

    def facts(self, agent: str) -> dict[str, str]:
        """Host-attested facts harvest last wrote on a claimed note."""
        note = self.claims[agent]
        return dict(note.get("facts") or {})

    def recorded(self, agent: str) -> dict[str, object]:
        """The bead return harvest last wrote on a claimed note."""
        note = self.claims[agent]
        return dict(note.get("return") or {})

    def pickups(self) -> int:
        """Every Work Log pickup line in the vault."""
        return sum(task.pickups for tasks in self.notes.values() for task in tasks)

    # ------------------------------------------------------------------ #
    # Plumbing
    # ------------------------------------------------------------------ #

    def _resolve_for_anchor(
        self, locator: str, intent_digest: str, occurrence: int
    ) -> tuple[str, Task]:
        try:
            return self.resolve(locator)
        except BobCommandError:
            pass
        # An id-less key may name nothing after an edit: re-resolve by intent.
        path = re.split(r"[@#]", locator, maxsplit=1)[0]
        twins = [
            t for t in self.notes.get(path, ()) if _hex(t.intent, 12) == intent_digest
        ]
        if len(twins) > occurrence:
            return path, twins[occurrence]
        raise self._error("anchor", "digest_mismatch", "changed", exit=3)

    def _mint(self, path: str, task: Task) -> str:
        base = re.sub(r"[^a-z0-9]+", "-", task.title.lower()).strip("-") or "task"
        taken = {t.block_id for t in self.notes[path]}
        candidate, n = base, 1
        while candidate in taken:
            n += 1
            candidate = f"{base}-{n}"
        return candidate

    def _writer(self, verb: str, task: Task | None = None) -> None:
        if not self.writer_ok:
            raise self._error(verb, "not_writer", "agents.writer is unset")
        if self.machines and self.host not in self.machines:
            raise self._error(
                verb, "not_writer", f"this host ({self.host}) is not configured"
            )
        if task is not None and self.machines and not self._ownership(task).owned:
            raise self._error(verb, "wrong_machine", "this host does not own the task")

    def _owner_fields(self, note: Mapping[str, Any]) -> dict[str, Any]:
        """``owner`` and ``owned`` on a note view, matching bob-cli."""
        if not self.owner_facts:
            return {}
        if self.invalid_routing:
            return {"owner": None, "owned": None}
        host = note.get("dispatch_host")
        if self.machines:
            owner = host if host in self.machines else self.default_machine
        else:
            owner = self.default_machine
        try:
            self._writer("update")
            self._note_writer("update", note)
        except BobCommandError as exc:
            if exc.error_code in ("wrong_machine", "not_writer"):
                owned: bool | None = False
            else:
                owned = None
        else:
            owned = True
        return {"owner": owner, "owned": owned}

    def _note_writer(self, verb: str, note: Mapping[str, Any]) -> None:
        """Match bob-cli ``MachineRouting.require_note_owner``.

        The claiming note's ``dispatch_host`` owns its updates, wherever the
        task points now. A note without it, or naming a host that is no longer
        configured, belongs to the default machine.
        """
        if not self.machines:
            return
        host = note.get("dispatch_host")
        owner = host if host in self.machines else self.default_machine
        if owner != self.host:
            raise self._error(verb, "wrong_machine", "this host does not own the note")

    def _injected(self, verb: str) -> None:
        code = self.fail_next.pop(verb, None)
        if code is not None:
            exit_code = 3 if code == "digest_mismatch" else 1
            raise self._error(verb, code, "injected", exit=exit_code)

    @staticmethod
    def _error(verb: str, code: str, message: str, *, exit: int = 2) -> BobCommandError:
        return BobCommandError(
            f"`bob agents {verb}` failed (exit {exit}): {message}",
            argv=("agents", verb),
            returncode=exit,
            payload={"ok": False, "error": {"code": code, "message": message}},
        )


def link_mirror(
    task: Task, *relations: tuple[str, dict[str, Any]], text: Sequence[Any] = ()
) -> None:
    """Give ``task`` one managed line per relation, and links in its title.

    Each relation is ``(kind, target)`` and each item of ``text`` is a target, all from
    :meth:`FakeVault.target`.
    """
    links = [{"t": "link", "display": item["display"], "target": item} for item in text]
    task.mirror = {
        "title_parts": [{"t": "text", "text": f"{task.title} "}, *links],
        "rows": [],
        "attachments": [],
        "metadata": {"tags": []},
        "relations": [
            {
                "kind": kind,
                "origin": "authored"
                if kind in {"depends-on", "links"}
                else "generated",
                "targets": [target],
            }
            for kind, target in relations
        ],
    }


def tagged(title: str, **changes: Any) -> Task:
    return Task(title=title, **changes)


def waits_on(state: str, reason: str, **changes: Any) -> dict[str, Any]:
    """bob's verdict on one link: a ``waits_for`` entry of the task that holds it."""
    return {
        "label": "starts after",
        "state": state,
        "reason": reason,
        "locator": "work.md#^parser",
        "title": "Fix the parser",
        "through": [],
    } | changes


#: The ``question`` facts of a question task nobody has answered.
UNANSWERED: dict[str, Any] = {
    "state": "unanswered",
    "signer": None,
    "stamp": None,
    "digest": None,
}


def answered(signer: str | None = "athena.k3", state: str = "answered") -> Any:
    """The ``question`` facts of an answered question (no signer means Bryan)."""
    return {
        "state": state,
        "signer": signer,
        "stamp": "2026-12-15 12:30",
        "digest": "sha256:" + "ab" * 32,
    }


def absent_block() -> dict[str, Any]:
    """The v2 wire for a task with no direct ``sase`` fence."""
    return {
        "state": "absent",
        "text": None,
        "line": None,
        "revision": None,
        "diagnostics": [],
    }


def present_block(text: str, *, line: int = 1) -> dict[str, Any]:
    """A valid ``sase_block`` wire dict over ``text`` with its exact digest."""
    from bob_sase.models import sase_block_digest

    return {
        "state": "present",
        "text": text,
        "line": line,
        "revision": sase_block_digest(text),
        "diagnostics": [],
    }


def invalid_block(code: str, *, line: int = 1) -> dict[str, Any]:
    """An ``invalid`` ``sase_block`` wire dict carrying one bob diagnostic."""
    return {
        "state": "invalid",
        "text": None,
        "line": line,
        "revision": None,
        "diagnostics": [{"code": code, "line": line, "message": f"{code} here"}],
    }


def told(*items: str | list[dict[str, Any]]) -> dict[str, Any]:
    """A readable ``agent_instructions`` wire value: plain items, or part lists."""
    return {
        "state": "present",
        "items": [
            {"text": item, "parts": [{"t": "text", "text": item}]}
            if isinstance(item, str)
            else {"text": "as written", "parts": item}
            for item in items
        ],
        "diagnostics": [],
    }


#: What bob says about ``- Run #plan first``.
CUT_SHORT = "item 1 is cut short at an unquoted #"


def untellable(message: str = CUT_SHORT) -> dict[str, Any]:
    """An ``agent_instructions`` wire value that bob cannot read."""
    problem = {"code": "comment_dropped", "line": 3, "message": message}
    return {"state": "invalid", "items": [], "diagnostics": [problem]}


def strip_tag(task: Task, *, link: str | None = None) -> None:
    """What a claim does to the line: consume the tag, maybe add a link."""
    task.mode = None
    if link:
        task.links.append(link)


def calls_of(vault: FakeVault, verb: str) -> Sequence[tuple[str, ...]]:
    return [call for call in vault.calls if call[0] == verb]


def enable_video_export(vault: FakeVault, monkeypatch: Any) -> None:
    """Serve the flicker fixture through the guarded attachment verb."""

    def export(locator: str, *, expect: str, index: int) -> RequestAttachment:
        assert index == 1
        assert expect == vault.request_for_task(locator).digest
        vault.calls.append(
            (
                "requests",
                "--task",
                locator,
                "--attachment-index",
                str(index),
                "--expect",
                expect,
            )
        )
        data = b"video" + bytes(118)
        return RequestAttachment(
            index=index,
            kind="video",
            ext="mp4",
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            data=data,
            positions=(ImagePosition("note", 1, 1),),
            note=locator.split("#")[0],
        )

    monkeypatch.setattr(
        vault, "attachment_export_available", lambda: True, raising=False
    )
    monkeypatch.setattr(vault, "request_attachment", export, raising=False)
