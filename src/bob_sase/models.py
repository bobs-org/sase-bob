"""Typed models for the ``bob agents … -f json`` contracts sase-bob reads.

Parsing is strict about the fields sase-bob acts on (a missing or mistyped
required field raises :class:`~bob_sase.errors.BobContractError`) and lenient
about everything else: unknown fields are kept in ``raw`` so a newer bob that
adds fields within the same ``schema_version`` never breaks the bridge.

The field lists follow the epic plan ``bob_sase_agent_identity`` and are
documented in ``docs/bob-contracts.md``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from itertools import chain
from pathlib import PurePosixPath
from typing import Any, Final, Literal, cast

from bob_sase.errors import BobContractError

Json = Mapping[str, Any]

#: Request modes, keyed by the reserved Bob tag family.
RequestMode = Literal["agent", "agent_plan", "agent_research"]
REQUEST_MODES: Final[frozenset[str]] = frozenset(
    {"agent", "agent_plan", "agent_research"}
)

#: Every agent-note state bob reserves (epic 1 writes only a subset).
AGENT_STATES: Final[frozenset[str]] = frozenset(
    {
        "claimed",
        "queued",
        "held",
        "running",
        "needs_you",
        "review",
        "review_thin",
        "declined",
        "failed",
        "unknown",
        "accepted",
        "dropped",
    }
)
#: The ``lane`` of a ``[-]`` task.
CANCELED_LANE: Final = "cancelled"
#: The ``lane`` of a ``[x]`` task.
DONE_LANE: Final = "done"
#: The lanes of a task that is over, one way or the other.
CLOSED_LANES: Final = frozenset({DONE_LANE, CANCELED_LANE})
#: States in which the bound agent has not yet returned.
ACTIVE_AGENT_STATES: Final[frozenset[str]] = frozenset(
    {"claimed", "queued", "held", "running", "needs_you"}
)
#: Agent-note states the source report counts as awaiting review. Core's report
#: API requires the count; nothing in sase-bob holds on it.
UNREVIEWED_STATES: Final[frozenset[str]] = frozenset({"review", "review_thin"})

#: ``bob agents requests`` first reports a structured ``sase_block`` at
#: ``schema_version: 2``.
SASE_BLOCK_SCHEMA_VERSION: Final = 2
#: ``bob agents requests`` first reports ``machine`` / ``machines`` at
#: ``schema_version: 3``.
REQUESTS_SCHEMA_VERSION: Final = 3
#: ``bob agents requests`` reports ``waits_for`` on every request at
#: ``schema_version: 4``, which it answers while ``relations.agent_wait_labels`` lists
#: any label.
WAITS_SCHEMA_VERSION: Final = 4
#: ``machine.source`` values bob emits on a schema 3 request.
MACHINE_SOURCES: Final = frozenset({"block", "default"})

#: The states of a task's direct ``sase`` fence (``bob agents requests`` v2).
SaseBlockState = Literal["absent", "present", "invalid"]
SASE_BLOCK_STATES: Final[frozenset[str]] = frozenset({"absent", "present", "invalid"})
#: The diagnostic codes bob reports for an ``invalid`` block. A newer bob may
#: add codes within ``schema_version: 2``; parsing keeps any non-empty code and
#: callers match on this set only to pick actionable copy.
SASE_BLOCK_DIAGNOSTIC_CODES: Final[frozenset[str]] = frozenset(
    {"unclosed_sase_block", "duplicate_sase_block", "ambiguous_sase_block_indent"}
)
#: ``revision``: ``sha256:`` plus 64 lowercase hex over the exact UTF-8 payload.
SASE_BLOCK_REVISION_PATTERN: Final = re.compile(r"^sha256:[0-9a-f]{64}$")


# --------------------------------------------------------------------------- #
# Field readers
# --------------------------------------------------------------------------- #


def _where(context: str, key: str) -> str:
    return f"{context}.{key}" if context else key


def require_mapping(value: object, context: str) -> Json:
    if not isinstance(value, Mapping):
        raise BobContractError(
            f"{context or 'bob output'}: expected a JSON object, got "
            f"{type(value).__name__}"
        )
    return cast(Json, value)


def _req_str(data: Json, key: str, context: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise BobContractError(
            f"{_where(context, key)}: expected a non-empty string, got {value!r}"
        )
    return value


def _opt_str(data: Json, key: str, context: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise BobContractError(
            f"{_where(context, key)}: expected a string or null, got {value!r}"
        )
    return value or None


def _opt_bool(data: Json, key: str, context: str, default: bool) -> bool:
    value = data.get(key, default)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise BobContractError(
            f"{_where(context, key)}: expected true or false, got {value!r}"
        )
    return value


def _req_bool(data: Json, key: str, context: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise BobContractError(
            f"{_where(context, key)}: expected true or false, got {value!r}"
        )
    return value


def _opt_int(data: Json, key: str, context: str) -> int | None:
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise BobContractError(
            f"{_where(context, key)}: expected a whole number, got {value!r}"
        )
    return value


def _count_or_zero(data: Json, key: str) -> int:
    """A count that only informs: anything but a nonnegative integer reads as 0."""
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def _text_or_none(data: Json, key: str) -> str | None:
    """One line that only informs: anything but text reads as absent."""
    value = data.get(key)
    return (" ".join(value.split()) or None) if isinstance(value, str) else None


def _req_positive_int(data: Json, key: str, context: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise BobContractError(
            f"{_where(context, key)}: expected a positive whole number, got {value!r}"
        )
    return value


def _req_sha256(data: Json, key: str, context: str) -> str:
    value = _req_str(data, key, context)
    if len(value) != 64 or any(char not in "0123456789abcdefABCDEF" for char in value):
        raise BobContractError(
            f"{_where(context, key)}: expected a 64-hex SHA-256 digest"
        )
    return value.lower()


def _list(data: Json, key: str, context: str) -> Sequence[Any]:
    value = data.get(key)
    if value is None:
        return ()
    if not isinstance(value, list):
        raise BobContractError(
            f"{_where(context, key)}: expected a list, got {type(value).__name__}"
        )
    return value


def _str_list(data: Json, key: str, context: str) -> tuple[str, ...]:
    items = _list(data, key, context)
    if not all(isinstance(item, str) for item in items):
        raise BobContractError(f"{_where(context, key)}: expected a list of strings")
    return tuple(items)


def _text_of(item: object, context: str, keys: Sequence[str]) -> str:
    """Read a list item that is either a bare string or an object with text."""
    if isinstance(item, str):
        return item
    if isinstance(item, Mapping):
        for key in keys:
            value = item.get(key)
            if isinstance(value, str):
                return value
    raise BobContractError(
        f"{context}: expected a string or an object with one of {list(keys)}"
    )


# --------------------------------------------------------------------------- #
# bob agents requests
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class InstructionProblem:
    """Why bob cannot read a note's ``agent_instructions``. It quotes no note."""

    code: str
    line: int | None
    message: str

    @classmethod
    def from_json(cls, value: object, context: str) -> InstructionProblem:
        data = require_mapping(value, context)
        return cls(
            code=_req_str(data, "code", context),
            line=_opt_int(data, "line", context),
            message=_req_str(data, "message", context),
        )


@dataclass(frozen=True, repr=False)
class NoteInstructions:
    """What one area or project note tells every agent working beneath it.

    ``items`` holds each one-line item as inline parts. A value bob cannot read
    has no items and at least one problem.
    """

    items: tuple[tuple[InlinePart, ...], ...] = ()
    problems: tuple[InstructionProblem, ...] = ()

    @classmethod
    def from_json(cls, value: object, context: str) -> NoteInstructions | None:
        if value is None:
            return None
        data = require_mapping(value, context)
        state = _req_str(data, "state", context)
        items = tuple(
            _parts(require_mapping(item, f"{context}.items[{i}]").get("parts"))
            for i, item in enumerate(_list(data, "items", context))
        )
        problems = tuple(
            InstructionProblem.from_json(item, f"{context}.diagnostics[{i}]")
            for i, item in enumerate(_list(data, "diagnostics", context))
        )
        shapes = {"present": (True, False), "invalid": (False, True)}
        if shapes.get(state) != (bool(items), bool(problems)):
            raise BobContractError(
                f"{context}: expected items when present, or diagnostics when invalid"
            )
        return cls(items, problems)

    @property
    def known(self) -> bool:
        """Whether this bridge can render every part. An embed is never sent."""
        return all(part.known and part.t != "embed" for part in chain(*self.items))


@dataclass(frozen=True)
class ParentChainEntry:
    """One note on the way from a task's residence note up to the root."""

    stem: str
    kind: str | None
    project_name_aliases: tuple[str, ...]
    sase_project: str | None
    path: str | None = None
    #: ``None`` when the note says nothing, and from a bob older than the property.
    instructions: NoteInstructions | None = field(default=None, repr=False)

    @classmethod
    def from_json(cls, value: object, context: str) -> ParentChainEntry:
        data = require_mapping(value, context)
        return cls(
            stem=_req_str(data, "stem", context),
            kind=_opt_str(data, "kind", context),
            project_name_aliases=_str_list(data, "project_name_aliases", context),
            sase_project=_opt_str(data, "sase_project", context),
            path=_opt_str(data, "path", context),
            instructions=NoteInstructions.from_json(
                data.get("agent_instructions"), f"{context}.agent_instructions"
            ),
        )


@dataclass(frozen=True)
class TaskReq:
    """One numbered task requirement (``{n, path, depth, state, text}``)."""

    number: int
    text: str
    path: str | None = None
    depth: int = 1
    state: str | None = None


@dataclass(frozen=True)
class TaskNote:
    """One note bullet under a task (``{stamp, signer, depth, text}``)."""

    text: str
    stamp: str | None = None
    signer: str | None = None
    depth: int = 1


@dataclass(frozen=True, repr=False)
class Report:
    """A linked report's optional facts. Only its saved repository gives an address."""

    title: str | None
    captured: str | None
    agent: str | None
    remote: str | None
    path: str | None

    @classmethod
    def from_json(cls, value: object) -> Report | None:
        if not isinstance(value, Mapping):
            return None
        repo = value.get("repo")
        address = repo if isinstance(repo, Mapping) else {}
        return cls(
            _text_or_none(value, "title"),
            _text_or_none(value, "captured"),
            _text_or_none(value, "agent"),
            _text_or_none(address, "remote"),
            _text_or_none(address, "path"),
        )


@dataclass(frozen=True, repr=False)
class LinkTarget:
    """Local resolution facts. Paths and target names stay off beads."""

    kind: str
    path: str | None
    stem: str | None
    fragment_kind: str | None
    locator: str | None
    title: str | None
    lane: str | None
    chain_stems: tuple[str, ...]
    agent_stems: tuple[str, ...]
    mail: bool
    report: Report | None = None

    @classmethod
    def from_json(cls, value: object) -> LinkTarget:
        data = require_mapping(value, "target")
        return cls(
            kind=_req_str(data, "kind", "target"),
            path=_opt_str(data, "path", "target"),
            stem=_opt_str(data, "stem", "target"),
            fragment_kind=_opt_str(data, "fragment_kind", "target"),
            locator=_opt_str(data, "locator", "target"),
            title=_opt_str(data, "title", "target"),
            lane=_opt_str(data, "lane", "target"),
            chain_stems=_str_list(data, "chain_stems", "target"),
            agent_stems=_str_list(data, "agent_stems", "target"),
            mail=_opt_bool(data, "mail", "target", False),
            report=Report.from_json(data.get("report")),
        )

    @property
    def known(self) -> bool:
        return self.kind in {"task", "note", "missing", "ambiguous"}


RELATION_KINDS: Final[frozenset[str]] = frozenset(
    {"depends-on", "blocks", "links", "linked-from"}
)
RELATION_ORIGINS: Final[frozenset[str]] = frozenset({"authored", "generated"})


@dataclass(frozen=True, repr=False)
class RelationTarget:
    """One managed-line target: display plus the same facts as an inline link."""

    display: str
    target: LinkTarget
    #: Bob's label for the link, and the label's one sentence. On ``linked-from`` it
    #: is the other task's label, read from that task's side.
    label: str | None = None
    label_description: str | None = None
    #: Bob gives this label to new agent reports itself, so nobody chose it.
    default_label: bool = False
    #: A generated ``💬 mentions`` entry, which never has a label.
    mention: bool = False

    @classmethod
    def from_json(cls, value: object) -> RelationTarget:
        data = require_mapping(value, "relation target")
        return cls(
            display=_opt_str(data, "display", "relation target") or "",
            target=LinkTarget.from_json(data),
            label=_text_or_none(data, "label"),
            label_description=_text_or_none(data, "label_description"),
            default_label=data.get("default_label") is True,
            mention=data.get("mention") is True,
        )

    @property
    def known(self) -> bool:
        return self.target.known


@dataclass(frozen=True)
class TaskRelation:
    """One managed Depends-On, Blocks, Links, or Linked-from line."""

    kind: str
    origin: str
    targets: tuple[RelationTarget, ...]

    @classmethod
    def from_json(cls, value: object) -> TaskRelation:
        data = require_mapping(value, "relation")
        items = data.get("targets")
        if not isinstance(items, list):
            raise BobContractError("relation.targets: expected a list")
        return cls(
            kind=_req_str(data, "kind", "relation"),
            origin=_req_str(data, "origin", "relation"),
            targets=tuple(RelationTarget.from_json(item) for item in items),
        )

    @property
    def known(self) -> bool:
        return (
            self.kind in RELATION_KINDS
            and self.origin in RELATION_ORIGINS
            and all(item.known for item in self.targets)
        )


@dataclass(frozen=True, repr=False)
class InlinePart:
    t: str
    text: str = ""
    display: str = ""
    target: LinkTarget | None = None
    url: str | None = None
    attachment: int | None = None

    @classmethod
    def from_json(cls, value: object) -> InlinePart:
        data = require_mapping(value, "part")
        t = _req_str(data, "t", "part")
        if t == "text":
            return cls(t, text=_req_str(data, "text", "part"))
        if t == "embed":
            return cls(t, attachment=_req_positive_int(data, "attachment", "part"))
        display = _opt_str(data, "display", "part") or ""
        if t == "link":
            return cls(
                t, display=display, target=LinkTarget.from_json(data.get("target"))
            )
        if t == "url":
            return cls(t, display=display, url=_req_str(data, "url", "part"))
        return cls(t)  # Unknown discriminators hold just this request.

    @property
    def known(self) -> bool:
        if self.t == "link":
            return self.target is not None and self.target.kind in {
                "task",
                "note",
                "missing",
                "ambiguous",
            }
        return self.t in {"text", "url", "embed"}


def _parts(value: object) -> tuple[InlinePart, ...]:
    if not isinstance(value, list):
        raise BobContractError("expected an inline part list")
    return tuple(InlinePart.from_json(item) for item in value)


@dataclass(frozen=True, repr=False)
class TaskRow:
    id: str
    parent: str | None
    depth: int
    role: str
    parts: tuple[InlinePart, ...]
    req_n: int | None = None
    path: str | None = None
    state: str | None = None
    created_at: str | None = None
    stamp: str | None = None
    signer: str | None = None
    name: str | None = None
    checked: bool | None = None
    info: str = ""
    text: str = ""
    title: str | None = None
    locator: str | None = None
    lane: str | None = None

    @classmethod
    def from_json(cls, value: object) -> TaskRow:
        data = require_mapping(value, "row")
        role = _req_str(data, "role", "row")
        if role == "code" and not isinstance(data.get("text"), str):
            raise BobContractError("expected code text")
        if role == "checklist" and not isinstance(data.get("checked"), bool):
            raise BobContractError("expected a checklist state")
        return cls(
            id=_req_str(data, "id", "row"),
            parent=_opt_str(data, "parent", "row"),
            depth=_req_positive_int(data, "depth", "row"),
            role=role,
            parts=_parts(data.get("parts", [])),
            req_n=_opt_int(data, "req_n", "row"),
            path=_opt_str(data, "path", "row"),
            state=_opt_str(data, "state", "row"),
            created_at=_opt_str(data, "created_at", "row"),
            stamp=_opt_str(data, "stamp", "row"),
            signer=_opt_str(data, "signer", "row"),
            name=_opt_str(data, "name", "row"),
            checked=_opt_bool(data, "checked", "row", False)
            if role == "checklist"
            else None,
            info=_opt_str(data, "info", "row") or "",
            text=_opt_str(data, "text", "row") or "",
            title=_opt_str(data, "title", "row"),
            locator=_opt_str(data, "locator", "row"),
            lane=_opt_str(data, "lane", "row"),
        )

    @property
    def known(self) -> bool:
        if self.role == "req":
            return (
                self.state
                in {"pending", "met", "moot", "dropped", "carried", "excluded"}
                and self.path is not None
                and self.req_n is not None
            )
        if self.role == "code":
            return not self.parts
        return self.role in {"note", "drawer", "checklist", "continuation", "subtask"}


@dataclass(frozen=True)
class TaskAttachment:
    n: int
    kind: str
    ext: str
    status: str
    path: str | None = field(repr=False)
    size_bytes: int | None
    owners: tuple[str, ...]

    @classmethod
    def from_json(cls, value: object) -> TaskAttachment:
        data = require_mapping(value, "attachment")
        return cls(
            n=_req_positive_int(data, "n", "attachment"),
            kind=_req_str(data, "kind", "attachment"),
            ext=_opt_str(data, "ext", "attachment") or "",
            status=_req_str(data, "status", "attachment"),
            path=_opt_str(data, "path", "attachment"),
            size_bytes=_opt_int(data, "size_bytes", "attachment"),
            owners=_str_list(data, "owners", "attachment"),
        )

    @property
    def known(self) -> bool:
        return self.kind in {
            "image",
            "video",
            "audio",
            "pdf",
            "text",
            "transclusion",
            "remote",
            "file",
        } and self.status in {
            "resolved",
            "missing",
            "ambiguous",
            "unsupported",
            "too_large",
            "remote",
        }


@dataclass(frozen=True, repr=False)
class TaskMetadata:
    type: str | None
    priority: str | None
    created: str | None
    scheduled: str | None
    start: str | None
    due: str | None
    tags: tuple[str, ...]

    @classmethod
    def from_json(cls, value: object) -> TaskMetadata:
        data = require_mapping(value, "metadata")
        return cls(
            type=_opt_str(data, "type", "metadata"),
            priority=_opt_str(data, "priority", "metadata"),
            created=_opt_str(data, "created", "metadata"),
            scheduled=_opt_str(data, "scheduled", "metadata"),
            start=_opt_str(data, "start", "metadata"),
            due=_opt_str(data, "due", "metadata"),
            tags=_str_list(data, "tags", "metadata"),
        )


@dataclass(frozen=True)
class TaskSnapshot:
    """The quoted task data an agent prompt may show (never macro-expanded)."""

    title: str
    reqs: tuple[TaskReq, ...]
    notes: tuple[TaskNote, ...]
    images: tuple[str, ...]
    title_parts: tuple[InlinePart, ...] | None = None
    rows: tuple[TaskRow, ...] | None = None
    attachments: tuple[TaskAttachment, ...] | None = None
    metadata: TaskMetadata | None = None
    relations: tuple[TaskRelation, ...] | None = None

    @classmethod
    def from_json(cls, value: object, context: str) -> TaskSnapshot:
        data = require_mapping(value, context)
        reqs: list[TaskReq] = []
        for index, item in enumerate(_list(data, "reqs", context), start=1):
            item_context = f"{context}.reqs[{index - 1}]"
            text = _text_of(item, item_context, ("text",))
            if not isinstance(item, Mapping):
                reqs.append(TaskReq(index, text))
                continue
            reqs.append(
                TaskReq(
                    number=_opt_int(item, "n", item_context) or index,
                    text=text,
                    path=_opt_str(item, "path", item_context),
                    depth=_opt_int(item, "depth", item_context) or 1,
                    state=_opt_str(item, "state", item_context),
                )
            )
        notes: list[TaskNote] = []
        for index, item in enumerate(_list(data, "notes", context)):
            item_context = f"{context}.notes[{index}]"
            text = _text_of(item, item_context, ("text",))
            if not isinstance(item, Mapping):
                notes.append(TaskNote(text))
                continue
            notes.append(
                TaskNote(
                    text=text,
                    stamp=_opt_str(item, "stamp", item_context),
                    signer=_opt_str(item, "signer", item_context),
                    depth=_opt_int(item, "depth", item_context) or 1,
                )
            )
        # Optional at the request boundary. A bad mirror must not abort a
        # multi-task scan or expose the offending vault value in a diagnostic.
        try:
            title_parts = _parts(data["title_parts"]) if "title_parts" in data else None
            rows = (
                tuple(TaskRow.from_json(item) for item in _list(data, "rows", context))
                if data.get("rows") is not None
                else None
            )
            attachments = (
                tuple(
                    TaskAttachment.from_json(item)
                    for item in _list(data, "attachments", context)
                )
                if data.get("attachments") is not None
                else None
            )
            metadata = (
                TaskMetadata.from_json(data["metadata"]) if "metadata" in data else None
            )
            relations = (
                tuple(
                    TaskRelation.from_json(item)
                    for item in _list(data, "relations", context)
                )
                if "relations" in data
                else None
            )
        except BobContractError:
            title_parts = rows = attachments = metadata = relations = None
        return cls(
            title_parts=title_parts,
            rows=rows,
            attachments=attachments,
            metadata=metadata,
            relations=relations,
            title=_req_str(data, "title", context),
            reqs=tuple(reqs),
            notes=tuple(notes),
            images=_str_list(data, "images", context),
        )


#: Owner kinds bob reports for one task-owned image embed.
IMAGE_OWNER_KINDS: Final[frozenset[str]] = frozenset(
    {"title", "note", "requirement", "checklist"}
)


@dataclass(frozen=True)
class ImagePosition:
    """One embed of a task-owned image (``owner_kind`` + 1-based positions)."""

    owner_kind: str
    owner_position: int
    embed_position: int
    line: int | None = field(default=None, repr=False)

    @classmethod
    def from_json(cls, value: object, context: str) -> ImagePosition:
        data = require_mapping(value, context)
        kind = _req_str(data, "owner_kind", context)
        if kind not in IMAGE_OWNER_KINDS:
            raise BobContractError(
                f"{context}.owner_kind: expected one of "
                f"{sorted(IMAGE_OWNER_KINDS)}, got {kind!r}"
            )
        return cls(
            owner_kind=kind,
            owner_position=_req_positive_int(data, "owner_position", context),
            embed_position=_req_positive_int(data, "embed_position", context),
            line=_opt_int(data, "line", context),
        )


@dataclass(frozen=True)
class RequestImage:
    """One bounded image from ``bob agents requests --image-index``.

    ``data`` and the source ``note`` stay out of :meth:`__repr__`. Callers must
    not copy either into logs, errors, or durable request fields.
    """

    index: int
    size: int
    sha256: str
    data: bytes = field(repr=False)
    positions: tuple[ImagePosition, ...]
    note: str = field(repr=False)

    def __repr__(self) -> str:
        return (
            f"RequestImage(index={self.index}, size={self.size}, "
            f"sha256={self.sha256!r}, positions={self.positions!r})"
        )

    @classmethod
    def from_json(cls, value: object, context: str = "image") -> RequestImage:
        data = require_mapping(value, context)
        index = _req_positive_int(data, "index", context)
        size = _req_positive_int(data, "size", context)
        sha256 = _req_sha256(data, "sha256", context)
        encoded = _req_str(data, "base64", context)
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise BobContractError(
                f"{context}.base64: expected standard base64 image bytes"
            ) from exc
        if len(raw) != size:
            raise BobContractError(
                f"{context}: decoded length {len(raw)} does not match size"
            )
        digest = hashlib.sha256(raw).hexdigest()
        if digest != sha256:
            raise BobContractError(f"{context}: decoded bytes do not match sha256")
        items = _list(data, "positions", context)
        if not items:
            raise BobContractError(f"{context}.positions: expected a non-empty list")
        positions = tuple(
            ImagePosition.from_json(item, f"{context}.positions[{i}]")
            for i, item in enumerate(items)
        )
        return cls(
            index=index,
            size=size,
            sha256=sha256,
            data=raw,
            positions=positions,
            note=_req_str(data, "note", context),
        )


@dataclass(frozen=True)
class RequestAttachment:
    """One bounded task-owned attachment from ``--attachment-index``."""

    index: int
    kind: str
    ext: str
    size: int
    sha256: str
    data: bytes = field(repr=False)
    positions: tuple[ImagePosition, ...]
    note: str = field(repr=False)

    def __repr__(self) -> str:
        return (
            f"RequestAttachment(index={self.index}, kind={self.kind!r}, "
            f"ext={self.ext!r}, size={self.size}, sha256={self.sha256!r}, "
            f"positions={self.positions!r})"
        )

    @classmethod
    def from_json(cls, value: object, context: str = "attachment") -> RequestAttachment:
        data = require_mapping(value, context)
        index = _req_positive_int(data, "index", context)
        size = _req_positive_int(data, "size", context)
        sha256 = _req_sha256(data, "sha256", context)
        encoded = _req_str(data, "base64", context)
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise BobContractError(
                f"{context}.base64: expected standard base64 attachment bytes"
            ) from exc
        if len(raw) != size:
            raise BobContractError(
                f"{context}: decoded length {len(raw)} does not match size"
            )
        if hashlib.sha256(raw).hexdigest() != sha256:
            raise BobContractError(f"{context}: decoded bytes do not match sha256")
        positions = tuple(
            ImagePosition.from_json(item, f"{context}.positions[{i}]")
            for i, item in enumerate(_list(data, "positions", context))
        )
        if not positions:
            raise BobContractError(f"{context}.positions: expected a non-empty list")
        return cls(
            index=index,
            kind=_req_str(data, "kind", context),
            ext=_req_str(data, "ext", context),
            size=size,
            sha256=sha256,
            data=raw,
            positions=positions,
            note=_req_str(data, "note", context),
        )


@dataclass(frozen=True)
class MailEntry:
    """One saved email a task links, as ``requests --task L --mail`` reports it.

    A stranger wrote ``title``, ``sender``, and most of ``text``, so ``repr``
    leaves them out. An email bob could not read has an ``error_code`` and no
    facts besides its ``path``.
    """

    path: str
    title: str | None = field(default=None, repr=False)
    sender: str | None = field(default=None, repr=False)
    thread_id: str | None = None
    updated: str | None = None
    text: str | None = field(default=None, repr=False)
    error_code: str | None = None
    error_message: str | None = field(default=None, repr=False)

    @classmethod
    def from_json(cls, value: object, context: str = "mail") -> MailEntry:
        data = require_mapping(value, context)
        code: str | None = None
        message: str | None = None
        if data.get("error") is not None:
            where = _where(context, "error")
            error = require_mapping(data["error"], where)
            code = _req_str(error, "code", where)
            message = _opt_str(error, "message", where)
        return cls(
            path=_req_str(data, "path", context),
            title=_opt_str(data, "title", context),
            sender=_opt_str(data, "sender", context),
            thread_id=_opt_str(data, "thread_id", context),
            updated=_opt_str(data, "updated", context),
            text=_opt_str(data, "text", context),
            error_code=code,
            error_message=message,
        )


def sase_block_digest(text: str) -> str:
    """The ``sha256:<64-hex>`` digest of an exact ``sase`` block payload.

    Matches ``bob-cli``'s ``note_tasks/sase_blocks.rs``: SHA-256 over the
    UTF-8 bytes of the dedented block interior, with no normalization.
    """
    return f"sha256:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"


@dataclass(frozen=True)
class SaseBlockDiagnostic:
    """One reason bob could not read a task's ``sase`` fence."""

    code: str
    line: int | None
    message: str

    @classmethod
    def from_json(
        cls, value: object, context: str = "diagnostic"
    ) -> SaseBlockDiagnostic:
        data = require_mapping(value, context)
        return cls(
            code=_req_str(data, "code", context),
            line=_opt_int(data, "line", context),
            message=_req_str(data, "message", context),
        )


@dataclass(frozen=True)
class SaseBlock:
    """A task's direct ``sase`` fence as ``bob agents requests`` v2 reports it.

    ``text`` is exact vault text, so it stays out of ``repr`` and out of every
    error this module raises. A fence that names a machine and holds no recipe
    is ``present`` with empty ``text`` on the wire; :meth:`AgentRequest.from_json`
    reads it as absent, so only a raw parse ever sees one.
    """

    state: SaseBlockState
    text: str | None = field(default=None, repr=False)
    line: int | None = None
    revision: str | None = None
    diagnostics: tuple[SaseBlockDiagnostic, ...] = ()

    @classmethod
    def absent(cls) -> SaseBlock:
        return cls(state="absent")

    @classmethod
    def for_text(cls, text: str, *, line: int | None = None) -> SaseBlock:
        """A ``present`` block over ``text`` with its exact digest."""
        return cls(
            state="present",
            text=text,
            line=line,
            revision=sase_block_digest(text),
        )

    @property
    def is_absent(self) -> bool:
        return self.state == "absent"

    @property
    def is_present(self) -> bool:
        return self.state == "present"

    @property
    def is_invalid(self) -> bool:
        return self.state == "invalid"

    @classmethod
    def from_json(cls, value: object, context: str = "sase_block") -> SaseBlock:
        data = require_mapping(value, context)
        state = data.get("state")
        if not isinstance(state, str) or state not in SASE_BLOCK_STATES:
            raise BobContractError(
                f"{_where(context, 'state')}: expected one of "
                f"{sorted(SASE_BLOCK_STATES)}"
            )
        line = _opt_int(data, "line", context)
        if line is not None and line < 1:
            raise BobContractError(
                f"{_where(context, 'line')}: expected a positive 1-based line"
            )
        raw_text = data.get("text")
        raw_revision = data.get("revision")
        diagnostics = tuple(
            SaseBlockDiagnostic.from_json(item, f"{context}.diagnostics[{i}]")
            for i, item in enumerate(_list(data, "diagnostics", context))
        )
        if state == "present":
            if not isinstance(raw_text, str):
                raise BobContractError(
                    f"{_where(context, 'text')}: a present block needs text"
                )
            if (
                not isinstance(raw_revision, str)
                or SASE_BLOCK_REVISION_PATTERN.fullmatch(raw_revision) is None
            ):
                raise BobContractError(
                    f"{_where(context, 'revision')}: expected sha256:<64 lowercase hex>"
                )
            if sase_block_digest(raw_text) != raw_revision:
                raise BobContractError(
                    f"{_where(context, 'revision')}: does not match the SHA-256 of "
                    f"{_where(context, 'text')}"
                )
            if diagnostics:
                raise BobContractError(
                    f"{_where(context, 'diagnostics')}: a present block has none"
                )
            return cls(state="present", text=raw_text, line=line, revision=raw_revision)
        if raw_text is not None or raw_revision is not None:
            raise BobContractError(
                f"{context}: an {state} block carries no text or revision"
            )
        if state == "invalid":
            if not diagnostics:
                raise BobContractError(
                    f"{_where(context, 'diagnostics')}: an invalid block needs "
                    "at least one diagnostic"
                )
            return cls(state="invalid", line=line, diagnostics=diagnostics)
        if diagnostics or line is not None:
            raise BobContractError(
                f"{context}: an absent block carries no line or diagnostics"
            )
        return cls.absent()


@dataclass(frozen=True)
class RequestFlags:
    """Facts that refuse a request, or limit which projects may take it."""

    gmail: bool = False
    recurring: bool = False
    prj_line: bool = False

    @classmethod
    def from_json(cls, value: object, context: str) -> RequestFlags:
        if value is None:
            return cls()
        data = require_mapping(value, context)
        return cls(
            gmail=_opt_bool(data, "gmail", context, False),
            recurring=_opt_bool(data, "recurring", context, False),
            prj_line=_opt_bool(data, "prj_line", context, False),
        )


@dataclass(frozen=True)
class MachineOwnership:
    """The owning machine Bob reported for one request (schema 3 ``machine``)."""

    name: str | None
    source: str
    known: bool
    owner: str | None
    owned: bool
    #: The block says ``sase @auto``: nobody has picked its machine yet. ``known`` is
    #: false then, and the default machine is the owner.
    auto: bool = False

    @classmethod
    def implicit(cls) -> MachineOwnership:
        """Pre-schema-3: this host is the only writer."""
        return cls(name=None, source="default", known=True, owner=None, owned=True)

    @classmethod
    def from_json(cls, value: object, context: str = "machine") -> MachineOwnership:
        data = require_mapping(value, context)
        source = _req_str(data, "source", context)
        if source not in MACHINE_SOURCES:
            raise BobContractError(
                f"{_where(context, 'source')}: expected one of "
                f"{sorted(MACHINE_SOURCES)}, got {source!r}"
            )
        return cls(
            name=_opt_str(data, "name", context),
            source=source,
            known=_req_bool(data, "known", context),
            owner=_opt_str(data, "owner", context),
            owned=_req_bool(data, "owned", context),
            auto=_opt_bool(data, "auto", context, False),
        )

    def to_json(self) -> dict[str, Any]:
        """As bob sends it, which leaves ``auto`` out unless it is true."""
        found = {
            "name": self.name,
            "source": self.source,
            "known": self.known,
            "owner": self.owner,
            "owned": self.owned,
        }
        return found | {"auto": True} if self.auto else found


@dataclass(frozen=True)
class MachinesRecord:
    """The top-level ``machines`` object on a schema 3 requests envelope."""

    current_host: str
    default: str | None
    configured: tuple[str, ...]

    @classmethod
    def unconfigured(cls) -> MachinesRecord:
        return cls(current_host="", default=None, configured=())

    @classmethod
    def from_json(cls, value: object, context: str = "machines") -> MachinesRecord:
        data = require_mapping(value, context)
        return cls(
            current_host=_req_str(data, "current_host", context),
            default=_opt_str(data, "default", context),
            configured=_str_list(data, "configured", context),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "current_host": self.current_host,
            "default": self.default,
            "configured": list(self.configured),
        }


def owner_of(request: AgentRequest) -> MachineOwnership:
    """The owning machine Bob reported for ``request``.

    One helper for intake, scan, draft, claim, gates, and reporting.
    """
    return request.machine


def moved_reason(ownership: MachineOwnership) -> str:
    """The drop / settle copy when a live line moved to another machine."""
    name = ownership.owner or ownership.name or "another machine"
    return f"moved to {name} · add #agent to run there"


def is_moved_reason(reason: str | None) -> bool:
    return isinstance(reason, str) and reason.startswith("moved to ")


def machine_suffix(request: AgentRequest) -> str:
    """`` on <machine>`` when the envelope lists configured machines."""
    if not request.configured_machines or request.machine.auto:
        return ""
    name = request.machine.name or request.machine.owner
    if not name:
        return ""
    return f" on {name}"


#: The one ``question.state`` that means nobody has answered yet.
UNANSWERED: Final = "unanswered"


@dataclass(frozen=True)
class QuestionFacts:
    """What bob says about a question task's answer, never the answer itself.

    ``state`` is ``unanswered``, ``answered``, ``filed``, or
    ``duplicate_answer``. A null ``signer`` on an answer means Bryan wrote it.
    """

    state: str
    signer: str | None = None
    stamp: str | None = None
    digest: str | None = None

    @property
    def has_answer(self) -> bool:
        """Any state but ``unanswered``, including one a newer bob adds."""
        return self.state != UNANSWERED

    @classmethod
    def from_json(cls, value: object, context: str) -> QuestionFacts | None:
        """``None`` for a task that is no question, or a bob that cannot say."""
        if value is None:
            return None
        data = require_mapping(value, context)
        return cls(
            state=_req_str(data, "state", context),
            signer=_opt_str(data, "signer", context),
            stamp=_opt_str(data, "stamp", context),
            digest=_opt_str(data, "digest", context),
        )


WaitState = Literal["finished", "waiting", "not_started", "needs_you", "refused"]
#: Every verdict this release knows. A newer one is a contract error, so that a task
#: never starts early because nobody here knew what it still waits for.
WAIT_STATES: Final[frozenset[str]] = frozenset(
    {"finished", "waiting", "not_started", "needs_you", "refused"}
)


@dataclass(frozen=True)
class TaskWait:
    """One link that keeps a task's agent from starting, and bob's verdict on it.

    bob judges the linked task, or what replaced it, and nothing here judges it again.
    The agent may start only when every ``state`` is ``finished``.
    """

    label: str
    state: WaitState
    #: Why, as a code. A newer bob may add some, and they only change the wording.
    reason: str
    #: The judged task; ``None`` when the link finds none.
    locator: str | None
    #: Its title, or the link as written when it finds none.
    title: str
    #: The locators of the replaced tasks between the link and the judged one.
    through: tuple[str, ...] = ()

    @classmethod
    def from_json(cls, value: object, context: str) -> TaskWait:
        data = require_mapping(value, context)
        state = _req_str(data, "state", context)
        if state not in WAIT_STATES:
            raise BobContractError(
                f"{_where(context, 'state')}: expected one of {sorted(WAIT_STATES)}, "
                f"got {state!r}",
                hint="update sase-bob",
            )
        return cls(
            label=_req_str(data, "label", context),
            state=cast("WaitState", state),
            reason=_req_str(data, "reason", context),
            locator=_opt_str(data, "locator", context),
            title=_req_str(data, "title", context),
            through=_str_list(data, "through", context),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "state": self.state,
            "reason": self.reason,
            "locator": self.locator,
            "title": self.title,
            "through": list(self.through),
        }


@dataclass(frozen=True)
class LoggedEvidence:
    """One evidence item of a logged run, and the link that bob verified for it."""

    text: str
    url: str | None = None
    #: How bob's host resolved the link: only ``linked`` stays in the run's own project.
    status: str | None = None

    @classmethod
    def from_json(cls, value: object, context: str) -> LoggedEvidence:
        data = require_mapping(value, context)
        link = data.get("link")
        facts = link if isinstance(link, Mapping) else {}
        return cls(
            text=_req_str(data, "text", context),
            url=_opt_str(facts, "url", f"{context}.link"),
            status=_opt_str(facts, "status", f"{context}.link"),
        )


@dataclass(frozen=True)
class LoggedRun:
    """One earlier run that a person filed in the task's Agent Log.

    bob lists a run only when its entry and its agent note name each other, and also one
    that nobody has settled and whose entry is gone (``entry`` is false).
    """

    stem: str
    agent: str
    bead: str | None
    visibility: str | None
    #: The machine that settles the run.
    owner: str | None
    log_settled_at: str | None
    #: The state the run had when it was logged. By now its note says ``dropped``.
    logged_state: str | None
    outcome: str | None
    summary: str | None
    verify: str | None
    evidence: tuple[LoggedEvidence, ...] = ()
    entry: bool = True

    @property
    def is_settled(self) -> bool:
        """Whether its owner said that nothing of the run is left."""
        return self.log_settled_at is not None

    @classmethod
    def from_json(cls, value: object, context: str) -> LoggedRun:
        data = require_mapping(value, context)
        stem = _req_str(data, "stem", context)
        return cls(
            stem=stem,
            agent=_opt_str(data, "agent", context) or stem,
            bead=_opt_str(data, "bead", context),
            visibility=_opt_str(data, "visibility", context),
            owner=_opt_str(data, "owner", context),
            log_settled_at=_opt_str(data, "log_settled_at", context),
            logged_state=_opt_str(data, "logged_state", context),
            outcome=_opt_str(data, "outcome", context),
            summary=_opt_str(data, "summary", context),
            verify=_opt_str(data, "verify", context),
            evidence=tuple(
                LoggedEvidence.from_json(item, f"{context}.evidence[{i}]")
                for i, item in enumerate(_list(data, "evidence", context))
            ),
            entry=_opt_bool(data, "entry", context, True),
        )


@dataclass(frozen=True)
class AgentRequest:
    """One task record from ``bob agents requests``."""

    locator: str
    block_id: str | None
    digest: str
    lane: str
    line: int | None
    blocked_reason: str | None
    eligible: bool
    mode: RequestMode | None
    residence: str
    parent_chain: tuple[ParentChainEntry, ...]
    snapshot: TaskSnapshot
    flags: RequestFlags
    agent_links: tuple[str, ...]
    raw: Json = field(repr=False, compare=False)
    #: Zero-based index among the note's identical task lines (twins).
    occurrence: int | None = None
    #: 16 hex of SHA-256 over the residence note's bytes.
    note_revision: str | None = None
    #: ``digest`` without managed refusal rows, the block ID, and agent links.
    intent_digest: str | None = None
    #: The task's direct ``sase`` fence (required on every request record).
    sase_block: SaseBlock = field(default_factory=SaseBlock.absent)
    #: The ``bob agents requests`` ``schema_version`` this record was read at.
    schema_version: int = SASE_BLOCK_SCHEMA_VERSION
    #: The owning machine (required on schema 3; implicit owner on older parses).
    machine: MachineOwnership = field(default_factory=MachineOwnership.implicit)
    #: Configured machine names from the envelope, for refusal copy.
    configured_machines: tuple[str, ...] = ()
    #: Unfinished TODOs bob counted in the task; 0 when bob did not say. It only
    #: words the worker's instructions and never decides anything.
    todo_count: int = 0
    #: The answer facts of a question task; ``None`` for any other task, and
    #: when bob is older than question tasks or has them switched off.
    question: QuestionFacts | None = None
    #: This bob can read a Gmail Task's email for its worker, and can accept the
    #: run. bob's answer does not say, so ``BobClient`` sets it on a Gmail Task;
    #: any other source leaves it false, which refuses the task.
    mail_readable: bool = False
    #: What the task's agent has to wait for, in the order of its links. Empty when
    #: nothing holds it, and on a bob whose ``relations.agent_wait_labels`` is empty.
    waits_for: tuple[TaskWait, ...] = ()
    #: The task's logged runs, newest first. Empty on a bob that logs none.
    logged_runs: tuple[LoggedRun, ...] = ()

    @property
    def stopping_runs(self) -> tuple[LoggedRun, ...]:
        """The logged runs of which something may be left. They hold the next one."""
        return tuple(run for run in self.logged_runs if not run.is_settled)

    def has_logged(self, bead_id: str | None) -> bool:
        """Whether the run of ``bead_id`` is filed in the task's Agent Log and over."""
        return bead_id is not None and any(
            run.entry and run.is_settled and bead_id in (run.bead, run.stem)
            for run in self.logged_runs
        )

    @property
    def mirror_capable(self) -> bool:
        """Can this version of the bridge account for the whole snapshot?"""
        snap = self.snapshot
        return (
            snap.title_parts is not None
            and snap.metadata is not None
            and snap.rows is not None
            and snap.attachments is not None
            and all(part.known for part in snap.title_parts)
            and all(
                row.known and all(part.known for part in row.parts) for row in snap.rows
            )
            and all(item.known for item in snap.attachments)
            and (snap.relations is None or all(item.known for item in snap.relations))
            and all(
                entry.instructions is None or entry.instructions.known
                for entry in self.parent_chain
            )
        )

    @property
    def dispatch_ready(self) -> bool:
        """True when bob sent the identity fields the dispatch loop needs."""
        return (
            self.occurrence is not None
            and self.note_revision is not None
            and self.intent_digest is not None
        )

    @property
    def link_stems(self) -> tuple[str, ...]:
        """The agent note stems linked on the task line (``sase-x7``)."""
        stems = (PurePosixPath(link.split("|", 1)[0]).name for link in self.agent_links)
        return tuple(stem.removesuffix(".md") for stem in stems)

    @classmethod
    def from_json(
        cls,
        value: object,
        context: str = "request",
        *,
        schema_version: int = SASE_BLOCK_SCHEMA_VERSION,
        machines: MachinesRecord | None = None,
    ) -> AgentRequest:
        data = require_mapping(value, context)
        sase_block = _request_sase_block(data, context, schema_version)
        mode = _opt_str(data, "mode", context)
        if mode is not None and mode not in REQUEST_MODES:
            raise BobContractError(
                f"{context}.mode: expected one of {sorted(REQUEST_MODES)} or null, "
                f"got {mode!r}"
            )
        blocked_reason = _opt_str(data, "blocked_reason", context)
        chain = tuple(
            ParentChainEntry.from_json(item, f"{context}.parent_chain[{i}]")
            for i, item in enumerate(_list(data, "parent_chain", context))
        )
        links = tuple(
            _text_of(
                item, f"{context}.agent_links[{i}]", ("target", "path", "link", "stem")
            )
            for i, item in enumerate(_list(data, "agent_links", context))
        )
        if schema_version >= REQUESTS_SCHEMA_VERSION:
            machine = MachineOwnership.from_json(
                data.get("machine"), f"{context}.machine"
            )
        else:
            machine = MachineOwnership.implicit()
        sase_block = _recipe_block(sase_block, machine, f"{context}.sase_block")
        configured = machines.configured if machines is not None else ()
        return cls(
            locator=_req_str(data, "locator", context),
            block_id=_opt_str(data, "block_id", context),
            digest=_req_str(data, "digest", context),
            lane=_req_str(data, "lane", context),
            line=_opt_int(data, "line", context),
            blocked_reason=blocked_reason,
            eligible=_opt_bool(data, "eligible", context, blocked_reason is None),
            mode=cast("RequestMode | None", mode),
            residence=_req_str(data, "residence", context),
            parent_chain=chain,
            snapshot=TaskSnapshot.from_json(
                data.get("snapshot"), f"{context}.snapshot"
            ),
            flags=RequestFlags.from_json(data.get("flags"), f"{context}.flags"),
            agent_links=links,
            raw=data,
            occurrence=_opt_int(data, "occurrence", context),
            note_revision=_opt_str(data, "note_revision", context),
            intent_digest=_opt_str(data, "intent_digest", context),
            sase_block=sase_block,
            schema_version=schema_version,
            machine=machine,
            configured_machines=configured,
            todo_count=_count_or_zero(data, "todo_count"),
            question=QuestionFacts.from_json(
                data.get("question"), f"{context}.question"
            ),
            waits_for=_request_waits(data, context, schema_version),
            logged_runs=tuple(
                LoggedRun.from_json(item, f"{context}.logged_runs[{i}]")
                for i, item in enumerate(_list(data, "logged_runs", context))
            ),
        )


def _recipe_block(
    block: SaseBlock, machine: MachineOwnership, context: str
) -> SaseBlock:
    """Read a fence that only names a machine as a task with no recipe.

    Bob reports ``sase @apollo`` over an empty body as ``present`` with empty
    ``text``: the fence picks the owner, and the task runs like plain
    ``#agent``. Bob never sends empty text without a machine in the fence.
    """
    if not block.is_present or block.text:
        return block
    if machine.source != "block":
        raise BobContractError(
            f"{_where(context, 'text')}: a present block that names no machine "
            "needs non-empty text"
        )
    return SaseBlock.absent()


def _request_sase_block(data: Json, context: str, schema_version: int) -> SaseBlock:
    """Require ``sase_block``; a missing field is not an absent recipe."""
    value = data.get("sase_block")
    if value is None:
        raise BobContractError(
            f"{_where(context, 'sase_block')}: schema_version {schema_version} "
            "requests must report sase_block",
        )
    return SaseBlock.from_json(value, _where(context, "sase_block"))


def _request_waits(
    data: Json, context: str, schema_version: int
) -> tuple[TaskWait, ...]:
    """Require ``waits_for`` at schema 4; a missing field is not an empty one."""
    if schema_version < WAITS_SCHEMA_VERSION:
        return ()
    if data.get("waits_for") is None:
        raise BobContractError(
            f"{_where(context, 'waits_for')}: schema_version {schema_version} "
            "requests must report waits_for",
        )
    return tuple(
        TaskWait.from_json(item, f"{_where(context, 'waits_for')}[{i}]")
        for i, item in enumerate(_list(data, "waits_for", context))
    )


@dataclass(frozen=True)
class RequestsReport:
    """``bob agents requests -f json``: every live task carrying a family tag."""

    schema_version: int
    requests: tuple[AgentRequest, ...]
    warnings: tuple[str, ...] = ()
    raw: Json = field(default_factory=dict, repr=False, compare=False)
    machines: MachinesRecord = field(default_factory=MachinesRecord.unconfigured)
    #: The labels that keep an agent waiting. ``None`` on a bob that does not know
    #: ``relations.agent_wait_labels``, and so would start such an agent at once.
    agent_wait_labels: tuple[str, ...] | None = None

    @classmethod
    def from_json(cls, data: Json, schema_version: int) -> RequestsReport:
        items = _list(data, "requests", "")
        if schema_version >= REQUESTS_SCHEMA_VERSION:
            machines = MachinesRecord.from_json(data.get("machines"), "machines")
        else:
            machines = MachinesRecord.unconfigured()
        return cls(
            schema_version=schema_version,
            requests=tuple(
                AgentRequest.from_json(
                    item,
                    f"requests[{i}]",
                    schema_version=schema_version,
                    machines=machines,
                )
                for i, item in enumerate(items)
            ),
            warnings=_str_list(data, "warnings", ""),
            raw=data,
            machines=machines,
            agent_wait_labels=(
                None
                if data.get("agent_wait_labels") is None
                else _str_list(data, "agent_wait_labels", "")
            ),
        )


# --------------------------------------------------------------------------- #
# Agent notes: bob agents list / show / update
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ChangeRequest:
    """A redo change request on an agent note (``bob agents redo``)."""

    id: str
    requested_at: str | None = None
    feedback: str | None = None

    @classmethod
    def from_json(
        cls, value: object, context: str = "change_request"
    ) -> ChangeRequest | None:
        if value is None:
            return None
        data = require_mapping(value, context)
        ident = _opt_str(data, "id", context)
        if not ident:
            return None
        return cls(
            id=ident,
            requested_at=_opt_str(data, "requested_at", context),
            feedback=_opt_str(data, "feedback", context),
        )


@dataclass(frozen=True)
class EvidenceLink:
    """One renderer-owned evidence suffix (``evidence_links[]``)."""

    index: int
    status: str
    url: str | None = None
    label: str | None = None
    project: str | None = None

    @classmethod
    def from_json(cls, value: object, context: str) -> EvidenceLink | None:
        """Parse one entry, or ``None`` when it is not a well-formed link.

        Malformed entries are skipped (not errors): a newer bob may widen
        the shape, and one odd suffix must not hide the whole note.
        """
        if not isinstance(value, Mapping):
            return None
        index = value.get("index")
        status = value.get("status")
        if (
            isinstance(index, bool)
            or not isinstance(index, int)
            or not isinstance(status, str)
            or not status
        ):
            return None
        url = value.get("url")
        label = value.get("label")
        project = value.get("project")
        return cls(
            index=index,
            status=status,
            url=url if isinstance(url, str) and url else None,
            label=label if isinstance(label, str) and label else None,
            project=project if isinstance(project, str) and project else None,
        )


def _evidence_links(data: Json, context: str) -> tuple[EvidenceLink, ...]:
    """Parse ``evidence_links[]``, skipping malformed entries."""
    links: list[EvidenceLink] = []
    for position, item in enumerate(_list(data, "evidence_links", context)):
        link = EvidenceLink.from_json(
            item, f"{_where(context, 'evidence_links')}[{position}]"
        )
        if link is not None:
            links.append(link)
    return tuple(links)


@dataclass(frozen=True)
class VaultSync:
    """What bob says about this machine's vault syncs."""

    #: A time no later than the start of the last sync that finished. ``None`` when bob
    #: cannot say.
    began_at: datetime | None = None
    #: When a sync last brought in a change to a task of an agent, to the second.
    agent_tasks_at: datetime | None = None


@dataclass(frozen=True)
class TaskChanges:
    """What an agent note says about the changes to its task during the run.

    These are Bob's ``task_changes_*`` keys and ``task_block_changed``. Bob leaves a key
    out of the note while it has its default here.
    """

    sent: int = 0
    at: str | None = None
    read_at: str | None = None
    #: ``sent``, ``read``, ``blocked``, or ``missed``.
    state: str | None = None
    missed: int = 0
    #: Why a change could not go to the bead: one of Bob's codes, never task text.
    reason: str | None = None
    block_changed: bool = False

    @classmethod
    def from_json(cls, data: Json, context: str) -> TaskChanges | None:
        """The facts of one note; ``None`` from a bob that does not know the keys."""
        if "task_changes_state" not in data:
            return None
        return cls(
            sent=_opt_int(data, "task_changes_sent", context) or 0,
            at=_opt_str(data, "task_changes_at", context),
            read_at=_opt_str(data, "task_changes_read_at", context),
            state=_opt_str(data, "task_changes_state", context),
            missed=_opt_int(data, "task_changes_missed", context) or 0,
            reason=_opt_str(data, "task_changes_reason", context),
            block_changed=data.get("task_block_changed") is True,
        )

    def flags(self) -> list[str]:
        """Every option of ``bob agents update`` that sets, or clears, these facts."""
        values = {
            "--task-changes-sent": str(self.sent),
            "--task-changes-at": self.at or "",
            "--task-changes-read-at": self.read_at or "",
            "--task-changes-state": self.state or "",
            "--task-changes-missed": str(self.missed),
            "--task-changes-reason": self.reason or "",
            "--task-block-changed": "true" if self.block_changed else "false",
        }
        return [part for pair in values.items() for part in pair]


@dataclass(frozen=True)
class AgentNote:
    """The facts of one ``agents/<YYYY>/<stem>.md`` agent note."""

    stem: str
    state: str
    state_since: str | None
    task: str | None
    project: str | None
    run: str | None
    agent: str | None
    path: str | None
    mode: str | None
    origin: str | None
    model: str | None
    host: str | None
    launched_at: str | None
    ended_at: str | None
    outcome: str | None
    summary: str | None
    verify: str | None
    evidence: int | None
    terminal: bool | None = None
    evidence_items: tuple[str, ...] = ()
    evidence_links: tuple[EvidenceLink, ...] = ()
    no_evidence: str | None = None
    raw: Json = field(default_factory=dict, repr=False, compare=False)
    #: A dispatch claim's request ID and bead (``origin: dispatch`` only).
    request: str | None = None
    bead: str | None = None
    #: Sparse dispatch keys the bridge writes at claim (``size``, ``visibility``,
    #: and the superseding generation's ``next`` pointer).
    size: str | None = None
    visibility: str | None = None
    next: str | None = None
    #: A pending redo change request (``bob agents redo``), if any.
    change_request: ChangeRequest | None = None
    #: Sparse one-line dispatch progress (e.g. ``Epic · 2/5``) and canonical
    #: report artifact ref (``file:explicit:<id>``), absent on older bob builds.
    progress: str | None = None
    report_artifact: str | None = None
    #: Sparse pending SASE notification ID on ``needs_you`` notes.
    gate_id: str | None = None
    #: The existing bead a dispatch run works on and its observed outcome.
    for_bead: str | None = None
    for_bead_state: str | None = None
    #: ``None`` when this bob does not know the keys.
    task_changes: TaskChanges | None = None
    #: Why the note has its state, as in ``Dropped · reason``.
    reason: str | None = None
    #: When a person filed the run in its task's Agent Log, which asks its owner to stop
    #: whatever is left of it, and when the owner said that nothing is. An older bob has
    #: neither key.
    logged_at: str | None = None
    log_settled_at: str | None = None
    #: The machine that owns this note's dispatch writes, and whether this host is it.
    #: Both are ``None`` on an older bob, or when machine routing is invalid.
    owner: str | None = None
    owned: bool | None = None

    @property
    def is_active(self) -> bool:
        """True while the bound agent has not yet returned."""
        return self.state in ACTIVE_AGENT_STATES

    @property
    def is_known_state(self) -> bool:
        return self.state in AGENT_STATES

    @property
    def is_logged(self) -> bool:
        """Whether only :mod:`bob_sase.logged_runs` may still act on the run."""
        return self.logged_at is not None

    @classmethod
    def from_json(cls, value: object, context: str = "agent_note") -> AgentNote:
        data = require_mapping(value, context)
        change: ChangeRequest | None = None
        if data.get("change_request") is not None:
            try:
                change = ChangeRequest.from_json(
                    data.get("change_request"), f"{context}.change_request"
                )
            except Exception:
                change = None
        return cls(
            stem=_req_str(data, "stem", context),
            state=_req_str(data, "state", context),
            state_since=_opt_str(data, "state_since", context),
            task=_opt_str(data, "task", context),
            project=_opt_str(data, "project", context),
            run=_opt_str(data, "run", context),
            agent=_opt_str(data, "agent", context),
            path=_opt_str(data, "path", context),
            mode=_opt_str(data, "mode", context),
            origin=_opt_str(data, "origin", context),
            model=_opt_str(data, "model", context),
            host=_opt_str(data, "host", context),
            launched_at=_opt_str(data, "launched_at", context),
            ended_at=_opt_str(data, "ended_at", context),
            outcome=_opt_str(data, "outcome", context),
            summary=_opt_str(data, "summary", context),
            verify=_opt_str(data, "verify", context),
            evidence=_opt_int(data, "evidence", context),
            terminal=(
                None
                if data.get("terminal") is None
                else _opt_bool(data, "terminal", context, False)
            ),
            evidence_items=_str_list(data, "evidence_items", context),
            evidence_links=_evidence_links(data, context),
            no_evidence=_opt_str(data, "no_evidence", context),
            raw=data,
            request=_opt_str(data, "request", context),
            bead=_opt_str(data, "bead", context),
            size=_opt_str(data, "size", context),
            visibility=_opt_str(data, "visibility", context),
            next=_opt_str(data, "next", context),
            change_request=change,
            progress=_opt_str(data, "progress", context),
            report_artifact=_opt_str(data, "report_artifact", context),
            gate_id=_opt_str(data, "gate_id", context),
            for_bead=_opt_str(data, "for_bead", context),
            for_bead_state=_opt_str(data, "for_bead_state", context),
            task_changes=TaskChanges.from_json(data, context),
            reason=_opt_str(data, "reason", context),
            logged_at=_opt_str(data, "logged_at", context),
            log_settled_at=_opt_str(data, "log_settled_at", context),
            owner=_opt_str(data, "owner", context),
            owned=(
                None
                if data.get("owned") is None
                else _opt_bool(data, "owned", context, False)
            ),
        )


@dataclass(frozen=True)
class AgentList:
    """``bob agents list -f json``."""

    schema_version: int
    agents: tuple[AgentNote, ...]
    warnings: tuple[str, ...] = ()
    raw: Json = field(default_factory=dict, repr=False, compare=False)

    @property
    def active(self) -> tuple[AgentNote, ...]:
        return tuple(note for note in self.agents if note.is_active)

    def count_by_state(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for note in self.agents:
            counts[note.state] = counts.get(note.state, 0) + 1
        return dict(sorted(counts.items()))

    @classmethod
    def from_json(cls, data: Json, schema_version: int) -> AgentList:
        return cls(
            schema_version=schema_version,
            agents=tuple(
                AgentNote.from_json(item, f"agents[{i}]")
                for i, item in enumerate(_list(data, "agents", ""))
            ),
            warnings=_str_list(data, "warnings", ""),
            raw=data,
        )


@dataclass(frozen=True)
class UpdateResult:
    """``bob agents update -f json``: the agent note after the write."""

    schema_version: int
    changed: bool
    state: str | None
    state_before: str | None
    stale_run: bool
    events_added: int
    agent: AgentNote
    raw: Json = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, data: Json, schema_version: int) -> UpdateResult:
        return cls(
            schema_version=schema_version,
            changed=_opt_bool(data, "changed", "", False),
            state=_opt_str(data, "state", ""),
            state_before=_opt_str(data, "state_before", ""),
            stale_run=_opt_bool(data, "stale_run", "", False),
            events_added=_opt_int(data, "events_added", "") or 0,
            agent=AgentNote.from_json(data.get("agent_note"), "agent_note"),
            raw=data,
        )


def _int_list(data: Json, key: str, context: str) -> tuple[int, ...]:
    """Parse a list of whole numbers, skipping anything else."""
    skipped: list[int] = []
    for item in _list(data, key, context):
        if isinstance(item, bool) or not isinstance(item, int):
            continue
        skipped.append(item)
    return tuple(skipped)


@dataclass(frozen=True)
class RelinkResult:
    """``bob agents relink -f json``: what the links-only rewrite did."""

    schema_version: int
    changed: bool
    skipped: tuple[int, ...] = ()
    warnings: tuple[str, ...] = ()
    path: str | None = None
    raw: Json = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, data: Json, schema_version: int) -> RelinkResult:
        return cls(
            schema_version=schema_version,
            changed=_opt_bool(data, "changed", "", False),
            skipped=_int_list(data, "skipped", ""),
            warnings=_str_list(data, "warnings", ""),
            path=_opt_str(data, "path", ""),
            raw=data,
        )


# --------------------------------------------------------------------------- #
# bob agents bind
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class BindResult:
    """``bob agents bind -f json``: one guarded task-line transaction."""

    schema_version: int
    changed: bool
    task: str
    block_id: str | None
    block_id_minted: bool
    lane_before: str | None
    lane: str | None
    lane_raised: bool
    digest: str | None
    link: str | None
    replaced: str | None
    work_log: str | None
    note_created: bool
    agent: AgentNote
    raw: Json = field(default_factory=dict, repr=False, compare=False)
    #: True when a bind adopted an existing dispatch claim's note.
    adopted: bool = False
    #: The family tags this bind consumed from the task line (``#agent``).
    consumed_tags: tuple[str, ...] = ()

    @classmethod
    def from_json(cls, data: Json, schema_version: int) -> BindResult:
        return cls(
            schema_version=schema_version,
            changed=_opt_bool(data, "changed", "", False),
            task=_req_str(data, "task", ""),
            block_id=_opt_str(data, "block_id", ""),
            block_id_minted=_opt_bool(data, "block_id_minted", "", False),
            lane_before=_opt_str(data, "lane_before", ""),
            lane=_opt_str(data, "lane", ""),
            lane_raised=_opt_bool(data, "lane_raised", "", False),
            digest=_opt_str(data, "digest", ""),
            link=_opt_str(data, "link", ""),
            replaced=_opt_str(data, "replaced", ""),
            work_log=_opt_str(data, "work_log", ""),
            note_created=_opt_bool(data, "note_created", "", False),
            agent=AgentNote.from_json(data.get("agent_note"), "agent_note"),
            raw=data,
            adopted=_opt_bool(data, "adopted", "", False),
            consumed_tags=_str_list(data, "consumed_tags", ""),
        )


# --------------------------------------------------------------------------- #
# bob agents anchor / place / refuse (dispatch writes, for the task's own machine)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class AnchorResult:
    """``bob agents anchor -f json``: the task's block ID, minted or found."""

    schema_version: int
    changed: bool
    locator: str
    block_id: str
    block_id_minted: bool
    path: str | None
    digest: str | None
    intent_digest: str | None
    note_revision: str | None
    raw: Json = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, data: Json, schema_version: int) -> AnchorResult:
        return cls(
            schema_version=schema_version,
            changed=_opt_bool(data, "changed", "", False),
            locator=_req_str(data, "locator", ""),
            block_id=_req_str(data, "block_id", ""),
            block_id_minted=_opt_bool(data, "block_id_minted", "", False),
            path=_opt_str(data, "path", ""),
            digest=_opt_str(data, "digest", ""),
            intent_digest=_opt_str(data, "intent_digest", ""),
            note_revision=_opt_str(data, "note_revision", ""),
            raw=data,
        )


@dataclass(frozen=True)
class PlaceResult:
    """``bob agents place -f json``: the machine that a ``sase @auto`` task got.

    ``changed`` is false when the block named one already. ``queued`` says that the name
    is not in the note yet; bob's other answers have it at once.
    """

    schema_version: int
    changed: bool
    queued: bool
    locator: str
    machine: str
    intent_digest: str | None
    raw: Json = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, data: Json, schema_version: int) -> PlaceResult:
        return cls(
            schema_version=schema_version,
            changed=_opt_bool(data, "changed", "", False),
            queued=_opt_bool(data, "queued", "", False),
            locator=_req_str(data, "locator", ""),
            machine=_req_str(data, "machine", ""),
            intent_digest=_opt_str(data, "intent_digest", ""),
            raw=data,
        )


#: What ``bob agents refuse`` did to the refusal row.
REFUSE_ACTIONS: Final[frozenset[str]] = frozenset(
    {"added", "replaced", "cleared", "unchanged"}
)


@dataclass(frozen=True)
class RefuseResult:
    """``bob agents refuse -f json``: the task's one managed refusal row."""

    schema_version: int
    changed: bool
    action: str
    locator: str
    row: str | None
    intent_digest: str | None
    raw: Json = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, data: Json, schema_version: int) -> RefuseResult:
        action = _req_str(data, "action", "")
        if action not in REFUSE_ACTIONS:
            raise BobContractError(
                f"action: expected one of {sorted(REFUSE_ACTIONS)}, got {action!r}"
            )
        return cls(
            schema_version=schema_version,
            changed=_opt_bool(data, "changed", "", False),
            action=action,
            locator=_req_str(data, "locator", ""),
            row=_opt_str(data, "row", ""),
            intent_digest=_opt_str(data, "intent_digest", ""),
            raw=data,
        )


#: What ``bob questions answer`` can say it did.
ANSWER_ACTIONS: Final = frozenset({"answered", "replaced", "unchanged"})


@dataclass(frozen=True)
class AnswerResult:
    """``bob questions answer -f json``: whose answer the task holds now.

    ``question`` leaves the answer's text out, like the request record does.
    ``raw`` still has it, so never log or print that.
    """

    schema_version: int
    changed: bool
    action: str
    locator: str
    question: QuestionFacts
    raw: Json = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, data: Json, schema_version: int) -> AnswerResult:
        action = _req_str(data, "action", "")
        if action not in ANSWER_ACTIONS:
            raise BobContractError(
                f"action: expected one of {sorted(ANSWER_ACTIONS)}, got {action!r}"
            )
        question = require_mapping(data.get("question"), "question")
        answer = require_mapping(question.get("answer"), "question.answer")
        return cls(
            schema_version=schema_version,
            changed=_opt_bool(data, "changed", "", False),
            action=action,
            locator=_req_str(question, "locator", "question"),
            question=QuestionFacts(
                state=_req_str(question, "state", "question"),
                signer=_opt_str(answer, "signer", "question.answer"),
                stamp=_opt_str(answer, "stamp", "question.answer"),
                digest=_opt_str(answer, "digest", "question.answer"),
            ),
            raw=data,
        )


def normalize_locator(text: str) -> str:
    """Trim a macro or CLI argument down to the locator bob reads.

    bob accepts ``note:block-id``, ``[[note#^block-id]]`` (with or without an
    alias), ``note#^block-id``, and stable keys; this only strips whitespace,
    stray backticks, and an embed ``!`` so a pasted link works as-is.
    """
    value = text.strip().strip("`").strip()
    if value.startswith("![["):
        value = value[1:]
    if "\n" in value or "\r" in value:
        return ""
    return value


__all__ = [
    "ACTIVE_AGENT_STATES",
    "AGENT_STATES",
    "ANSWER_ACTIONS",
    "CANCELED_LANE",
    "DONE_LANE",
    "IMAGE_OWNER_KINDS",
    "MACHINE_SOURCES",
    "REFUSE_ACTIONS",
    "RELATION_KINDS",
    "RELATION_ORIGINS",
    "REQUESTS_SCHEMA_VERSION",
    "REQUEST_MODES",
    "SASE_BLOCK_DIAGNOSTIC_CODES",
    "SASE_BLOCK_REVISION_PATTERN",
    "SASE_BLOCK_SCHEMA_VERSION",
    "SASE_BLOCK_STATES",
    "UNANSWERED",
    "UNREVIEWED_STATES",
    "WAITS_SCHEMA_VERSION",
    "WAIT_STATES",
    "AgentList",
    "AgentNote",
    "AgentRequest",
    "AnchorResult",
    "AnswerResult",
    "BindResult",
    "EvidenceLink",
    "ImagePosition",
    "InlinePart",
    "LinkTarget",
    "LoggedEvidence",
    "LoggedRun",
    "MachineOwnership",
    "MachinesRecord",
    "MailEntry",
    "ParentChainEntry",
    "PlaceResult",
    "QuestionFacts",
    "RefuseResult",
    "RelationTarget",
    "RelinkResult",
    "RequestAttachment",
    "RequestFlags",
    "RequestImage",
    "RequestMode",
    "RequestsReport",
    "SaseBlock",
    "SaseBlockDiagnostic",
    "SaseBlockState",
    "TaskAttachment",
    "TaskChanges",
    "TaskMetadata",
    "TaskNote",
    "TaskRelation",
    "TaskReq",
    "TaskRow",
    "TaskSnapshot",
    "TaskWait",
    "UpdateResult",
    "WaitState",
    "is_moved_reason",
    "machine_suffix",
    "moved_reason",
    "normalize_locator",
    "owner_of",
    "require_mapping",
    "sase_block_digest",
]
