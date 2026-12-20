"""One ordered, byte-free task mirror for beads and the local #bob prompt."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import chain
from pathlib import PurePosixPath
from typing import Final, Literal

from bob_sase.models import (
    AgentRequest,
    InlinePart,
    TaskAttachment,
    TaskMetadata,
    TaskRow,
)


class MirrorPolicy(StrEnum):
    bead = "bead"
    local_prompt = "local_prompt"


LinkRenderer = Callable[[InlinePart, MirrorPolicy], str]
Disposition = Literal["rendered", "placeholdered", "held"]
HOLD_MESSAGES: Final = {
    "media_capability": "update bob-cli and sase-bob to read the full task snapshot",
    "attachment_capability": "update bob-cli and sase-bob to mirror task attachments",
    "attachment_not_found": "resolve the missing or ambiguous task attachment",
    "attachment_too_large": "reduce the task attachment below the export limit",
    "attachment_unsupported": "this bridge cannot mirror that attachment type",
}


@dataclass(frozen=True)
class MirrorAttachment:
    source: TaskAttachment
    label: str
    attachment_index: int | None = None
    image_index: int | None = None


@dataclass(frozen=True)
class MirrorParity:
    rows: Mapping[str, Disposition] = field(default_factory=dict)
    attachments: Mapping[int, Disposition] = field(default_factory=dict)


@dataclass(frozen=True)
class MirrorRender:
    text: str = field(repr=False)
    attachments: tuple[MirrorAttachment, ...] = ()
    holds: tuple[str, ...] = ()
    parity: MirrorParity = field(default_factory=MirrorParity)


def _link(part: InlinePart, policy: MirrorPolicy) -> str:
    """Beads still strip links. Local prompts retain their read-only context."""
    if policy == MirrorPolicy.bead:
        return ""
    target = part.target
    address = part.url
    if target:
        address = target.locator or target.path
    if part.display and address and address != part.display:
        return f"{part.display} ({address})"
    return part.display or address or "[link withheld]"


def _metadata(meta: TaskMetadata) -> str:
    fields = (
        ("Type", meta.type),
        ("Priority", meta.priority),
        ("Created", meta.created),
        ("Scheduled", meta.scheduled),
        ("Start", meta.start),
        ("Due", meta.due),
        ("Tags", " ".join(meta.tags)),
    )
    return " · ".join(f"{name}: {value}" for name, value in fields if value)


def _attachment_hold(item: TaskAttachment, policy: MirrorPolicy) -> str | None:
    if item.status in {"missing", "ambiguous"}:
        return "attachment_not_found"
    if item.status == "too_large":
        return "attachment_too_large"
    if item.kind == "file" or item.status != "resolved":
        return "attachment_unsupported"
    if policy == MirrorPolicy.bead and item.kind not in {
        "image",
        "video",
        "audio",
        "pdf",
        "text",
    }:
        return "attachment_unsupported"
    if (
        not item.path
        or PurePosixPath(item.path).is_absolute()
        or ".." in PurePosixPath(item.path).parts
    ):
        return "media_capability"
    return None


def _format_row(row: TaskRow, text: str, policy: MirrorPolicy) -> str:
    if row.role == "req":
        mark = " " if row.state == "pending" else row.state
        birth = " +" + row.created_at.replace("T", " ") if row.created_at else ""
        return f"{row.path}. [{mark}] {text}{birth}"
    if row.role == "checklist":
        return f"- [{'x' if row.checked else ' '}] {text}"
    if row.role == "drawer":
        return f"**{text}**"
    if row.role == "code":
        fence = backtick_fence(row.text)
        return f"{fence}{row.info}\n{row.text}\n{fence}"
    if row.role == "subtask":
        lane = f" [{row.lane}]" if row.lane else ""
        locator = (
            f" ({row.locator})"
            if row.locator and policy == MirrorPolicy.local_prompt
            else ""
        )
        return f"- Subtask{lane}: {text}{locator}"
    if row.role == "continuation":
        return text
    stamp = " · ".join(value for value in (row.stamp, row.signer) if value)
    return f"- {stamp} — {text}" if stamp else f"- {text}"


def backtick_fence(text: str) -> str:
    """One more backtick than any run inside, including nested code fences."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _valid_structure(request: AgentRequest) -> bool:
    """Reject dangling references, conflicting ownership, and duplicate keys."""
    snap = request.snapshot
    depths: dict[str | None, int] = {None: 0}
    owners: dict[int, set[str]] = {}
    for index, item in enumerate(snap.attachments or (), 1):
        if item.n != index:
            return False
        owners[item.n] = set()
    for row in snap.rows or ():
        if row.id == "title" or row.id in depths or row.parent not in depths:
            return False
        if row.depth != depths[row.parent] + 1:
            return False
        depths[row.id] = row.depth
    for owner, parts in chain(
        [("title", snap.title_parts or ())],
        ((row.id, row.parts) for row in snap.rows or ()),
    ):
        for part in parts:
            if part.t == "embed":
                if part.attachment is None or part.attachment not in owners:
                    return False
                owners[part.attachment].add(owner)
    return all(
        owners[item.n] and owners[item.n] == set(item.owners)
        for item in snap.attachments or ()
    )


class _Renderer:
    def __init__(
        self,
        request: AgentRequest,
        policy: MirrorPolicy,
        links: LinkRenderer,
        attachment_labels: Mapping[int, str],
    ):
        self.policy = policy
        self.links = links
        self.holds: list[str] = []
        self.attachments: list[MirrorAttachment] = []
        self.labels: dict[int, str] = {}
        self.attachment_states: dict[int, Disposition] = {}
        self.row_states: dict[str, Disposition] = {}
        snap = request.snapshot
        paths = {request.residence, *snap.images}
        paths.update(item.path for item in snap.attachments or () if item.path)
        paths.update(entry.path for entry in request.parent_chain if entry.path)
        for parts in chain(
            [snap.title_parts or ()], (row.parts for row in snap.rows or ())
        ):
            paths.update(
                part.target.path for part in parts if part.target and part.target.path
            )
        paths.update(path.rsplit("/", 1)[-1] for path in snap.images)
        self.paths = sorted(filter(None, paths), key=len, reverse=True)
        self._plan_attachments(request, attachment_labels)

    def _plan_attachments(
        self, request: AgentRequest, attachment_labels: Mapping[int, str]
    ) -> None:
        snap = request.snapshot
        image_indexes = {path: n for n, path in enumerate(snap.images, 1)}
        counts: Counter[str] = Counter()
        for item in snap.attachments or ():
            counts[item.kind] += 1
            if item.kind == "transclusion":
                self.labels[item.n] = "[embedded note withheld]"
                self.attachment_states[item.n] = "placeholdered"
                continue
            if item.kind == "remote":
                self.labels[item.n] = "[remote media withheld]"
                self.attachment_states[item.n] = "placeholdered"
                continue
            reason = _attachment_hold(item, self.policy)
            index = item.n
            if not re.fullmatch("[a-zA-Z0-9]+", item.ext):
                label = "[attachment withheld]"
                reason = reason or "media_capability"
            else:
                label = f"{item.kind}-{counts[item.kind]}.{item.ext}"
            label = attachment_labels.get(index, label)
            self.labels[item.n] = label
            if reason:
                self.holds.append(reason)
                self.attachment_states[item.n] = "held"
            else:
                self.attachments.append(
                    MirrorAttachment(
                        item,
                        label,
                        attachment_index=index,
                        image_index=(
                            image_indexes.get(item.path or "")
                            if item.kind == "image"
                            else None
                        ),
                    )
                )
                self.attachment_states[item.n] = "rendered"

    def protect(self, text: str) -> str:
        """Guard literal code, free text and metadata outside structured links."""
        if self.policy == MirrorPolicy.local_prompt:
            return text
        for pattern in _STRIPPED:
            text = pattern.sub("[link withheld]", text)
        for path in self.paths:
            text = text.replace(path, "[path withheld]")
        return text

    def inline(self, parts: tuple[InlinePart, ...]) -> tuple[str, Disposition]:
        pieces: list[str] = []
        state: Disposition = "rendered"
        stripped = False
        for part in parts:
            if part.t == "embed":
                assert part.attachment is not None
                pieces.append(self.labels[part.attachment])
                disposition = self.attachment_states[part.attachment]
                if disposition == "held" or state == "rendered":
                    state = disposition
            elif part.t == "text":
                literal = self.protect(part.text)
                if literal != part.text and state == "rendered":
                    state = "placeholdered"
                pieces.append(literal)
            else:
                link = self.links(part, self.policy)
                stripped |= not link
                pieces.append(link or " ")
        body = "".join(pieces).strip()
        if stripped:
            body = " ".join(body.split())
            if not body:
                return "[link withheld]", "placeholdered"
        return body, state

    def render(self, request: AgentRequest) -> MirrorRender:
        snap = request.snapshot
        assert snap.title_parts is not None and snap.metadata is not None
        title, _ = self.inline(snap.title_parts)
        if not title:
            self.holds.append("media_capability")
        lines = [title]
        metadata = _metadata(snap.metadata)
        if metadata:
            lines.append(self.protect(metadata))

        # Bob already reports pre-order. Descendants inherit the owner's
        # section, even when a retired branch sits inside a pending one.
        sections: dict[str, list[str]] = {
            "Requirements": [],
            "Retired requirements": [],
            "Notes": [],
        }
        owners: dict[str, str] = {}
        previous: TaskRow | None = None
        for row in snap.rows or ():
            section = owners.get(row.parent or "", "Notes")
            if row.role == "req":
                section = (
                    "Requirements" if row.state == "pending" else "Retired requirements"
                )
            owners[row.id] = section
            target = sections[section]
            text, state = self.inline(row.parts)
            if row.role == "drawer" and not row.parts:
                text = row.name or ""
            elif row.role == "subtask" and not row.parts:
                text = row.title or ""
            if row.role != "code" and not text:
                self.holds.append("media_capability")
                state = "held"
                text = "[empty row withheld]"
            body = _format_row(row, text, self.policy)
            # Structured parts are already protected. Never filter generated
            # labels (a file may itself be named image-1.png) or hook output.
            safe = body if row.parts else self.protect(body)
            if safe != body and state == "rendered":
                state = "placeholdered"
            if (
                row.role == "continuation"
                and previous is not None
                and previous.role != "code"
                and (
                    previous.id == row.parent
                    or (
                        previous.role == "continuation"
                        and previous.parent == row.parent
                    )
                )
            ):
                target[-1] += " " + safe
            else:
                indent = "  " * (row.depth - 1)
                target.extend(indent + line for line in safe.split("\n"))
            self.row_states[row.id] = state
            previous = row
        for heading, contents in sections.items():
            if contents:
                lines.extend(["", f"{heading}:", *contents])
        return MirrorRender(
            text="\n".join(lines),
            attachments=tuple(self.attachments),
            holds=tuple(dict.fromkeys(self.holds)),
            parity=MirrorParity(self.row_states, self.attachment_states),
        )


def render_task_mirror(
    request: AgentRequest,
    policy: MirrorPolicy,
    *,
    links: LinkRenderer = _link,
    image_labels: Mapping[int, str] | None = None,
    attachment_labels: Mapping[int, str] | None = None,
) -> MirrorRender:
    """Render without IO. Holds veto the entire bead before attachment export."""
    if policy not in (MirrorPolicy.bead, MirrorPolicy.local_prompt):
        raise ValueError("unknown task mirror policy")
    if not request.mirror_capable or not _valid_structure(request):
        return MirrorRender(
            text="",
            holds=("media_capability",),
            parity=MirrorParity(
                {row.id: "held" for row in request.snapshot.rows or ()},
                {item.n: "held" for item in request.snapshot.attachments or ()},
            ),
        )
    labels = attachment_labels if attachment_labels is not None else image_labels
    return _Renderer(request, policy, links, labels or {}).render(request)


#: Link and image syntax, stripped whole (target, alias, label, and URL), so
#: no note name, image path, or mail link crosses into the bead.
_STRIPPED: Final = tuple(
    re.compile(pattern)
    for pattern in (
        r"<[A-Za-z][A-Za-z0-9+.-]*:[^>\s]*>",  # <https://…> autolinks
        r"!?\[\[[^\]]*\]\]",  # wikilinks and embeds
        r"!?\[[^\]]*\]\([^)]*\)",  # Markdown links and images
        r"\b[A-Za-z][A-Za-z0-9+.-]*://\S+",  # bare URLs
        r"\bmailto:\S+",
    )
)


def clean_line(text: str) -> str:
    """One line of task text with every link and image removed."""
    for pattern in _STRIPPED:
        text = pattern.sub(" ", text)
    return " ".join(text.split())


def leaks_links(text: str) -> bool:
    """True when ``text`` still contains link or image syntax harvest must refuse."""
    return bool(text) and any(pattern.search(text) for pattern in _STRIPPED)
