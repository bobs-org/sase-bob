"""One ordered, byte-free task mirror for beads and the local #bob prompt."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import chain
from pathlib import PurePosixPath
from typing import Final, Literal
from urllib.parse import parse_qsl, urlsplit

from bob_sase.models import (
    AgentRequest,
    InlinePart,
    LinkTarget,
    TaskAttachment,
    TaskMetadata,
    TaskRow,
    TaskSnapshot,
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
    #: Bob relation kind plus bound bead id, in first-seen order.
    related_beads: tuple[tuple[str, str], ...] = ()


_CREDENTIAL_QUERY_KEYS: Final = frozenset(
    {"token", "key", "sig", "secret", "auth", "code"}
)
RELATION_HEADINGS: Final = (
    ("depends-on", "Depends on"),
    ("blocks", "Blocks"),
    ("links", "Links"),
    ("linked-from", "Linked from"),
)


def _public_https(url: str) -> bool:
    """True for an https URL a public bead may keep as an autolink."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = parsed.hostname
    if not host:
        return False
    folded = host.casefold().rstrip(".")
    if folded == "localhost" or folded.endswith((".local", ".ts.net")):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return False
    query_keys = {
        key.casefold() for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    }
    return query_keys.isdisjoint(_CREDENTIAL_QUERY_KEYS)


def _bound_bead_id(target: LinkTarget, bound: Mapping[str, str]) -> str | None:
    if target.kind != "task":
        return None
    if target.locator and target.locator in bound:
        return bound[target.locator]
    for stem in target.agent_stems:
        if stem in bound:
            return bound[stem]
    return None


def _chain_stems(request: AgentRequest) -> tuple[str, ...]:
    if request.parent_chain:
        return tuple(entry.stem for entry in request.parent_chain)
    stem = PurePosixPath(request.residence).stem or request.residence
    return (stem,)


def _in_private_chain(request: AgentRequest, private: frozenset[str]) -> bool:
    """True when the task sits in or under a private source: name no note then."""
    return any(stem.casefold() in private for stem in _chain_stems(request))


def _locator_header(request: AgentRequest, private: frozenset[str]) -> str | None:
    stems = _chain_stems(request)
    if _in_private_chain(request, private):
        return None
    tail = "".join(f" ‹ {stem}" for stem in stems[1:])  # noqa: RUF001
    return f"Task: {request.locator} · in {stems[0]}{tail}"


#: What stands in for a link whose label and target must not be shown.
PRIVATE_LINK: Final = "[private link]"


def _local_link(part: InlinePart) -> str:
    """Local prompts retain raw locators and URLs, except for a link to an email.

    A mail link's label is the email's subject, so a stranger wrote it.
    """
    target = part.target
    if target and target.mail:
        return PRIVATE_LINK
    address = part.url
    if target:
        address = target.locator or target.path
    if part.display and address and address != part.display:
        return f"{part.display} ({address})"
    return part.display or address or "[link withheld]"


@dataclass(frozen=True)
class SurgicalLinks:
    """Bead link policy: display, vetted https, bead rewrites, withheld labels."""

    private_sources: frozenset[str] = frozenset()
    bound_beads: Mapping[str, str] = field(default_factory=dict)

    def __call__(self, part: InlinePart, policy: MirrorPolicy) -> str:
        if policy == MirrorPolicy.local_prompt:
            return _local_link(part)
        if part.t == "url":
            return self.render_url(part.display, part.url or "")
        if part.t == "link":
            if part.target is None:
                return part.display or "[link withheld]"
            return self.render_target(part.display, part.target, with_lane=False)
        return part.display or ""

    def render_url(self, display: str, url: str) -> str:
        if _public_https(url):
            return f"{display} <{url}>".strip()
        return f"{display} [link withheld]".strip()

    def _is_private(self, target: LinkTarget) -> bool:
        return target.mail or any(
            stem.casefold() in self.private_sources for stem in target.chain_stems
        )

    def names_target(self, display: str, target: LinkTarget) -> bool:
        """True when a Related line would say which target it means.

        Bob labels a managed link without an alias with its note's stem, which
        does not identify a task or fragment inside that note. The target's own
        title and locator stay off beads, so such a line has nothing to add.
        """
        if self._is_private(target) or target.kind in {"missing", "ambiguous"}:
            return False
        if _bound_bead_id(target, self.bound_beads):
            return True
        if target.kind == "note" and not target.fragment_kind:
            return bool((display or target.stem or "").strip())
        label = display.strip()
        return bool(label) and label != (target.stem or "").strip()

    def render_target(
        self, display: str, target: LinkTarget, *, with_lane: bool
    ) -> str:
        if self._is_private(target):
            return PRIVATE_LINK
        if target.kind in {"missing", "ambiguous"}:
            body = display or target.kind
        else:
            bead_id = _bound_bead_id(target, self.bound_beads)
            if bead_id:
                body = f"{display} (bead:{bead_id})".strip()
            else:
                body = display or target.stem or ""
        if with_lane and target.lane and body != PRIVATE_LINK:
            return f"{body} [{target.lane}]".strip()
        return body or "[link withheld]"


def _link(part: InlinePart, policy: MirrorPolicy) -> str:
    """Default renderer: surgical on beads, raw non-mail locators on local prompts."""
    return SurgicalLinks()(part, policy)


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
        surgical: SurgicalLinks,
        extra_parts: Iterable[tuple[InlinePart, ...]] = (),
    ):
        self.policy = policy
        self.links = links
        self.surgical = surgical
        self.holds: list[str] = []
        self.attachments: list[MirrorAttachment] = []
        self.labels: dict[int, str] = {}
        self.attachment_states: dict[int, Disposition] = {}
        self.row_states: dict[str, Disposition] = {}
        self.related_beads: tuple[tuple[str, str], ...] = ()
        snap = request.snapshot
        paths = {request.residence, *snap.images}
        paths.update(item.path for item in snap.attachments or () if item.path)
        paths.update(entry.path for entry in request.parent_chain if entry.path)
        for parts in chain(
            [snap.title_parts or ()],
            (row.parts for row in snap.rows or ()),
            extra_parts,
        ):
            paths.update(
                part.target.path for part in parts if part.target and part.target.path
            )
        for relation in snap.relations or ():
            paths.update(
                item.target.path for item in relation.targets if item.target.path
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

    def _related_section(self, snap: TaskSnapshot) -> list[str]:
        if self.policy != MirrorPolicy.bead or not snap.relations:
            return []
        groups: dict[str, list[str]] = {kind: [] for kind, _ in RELATION_HEADINGS}
        related: list[tuple[str, str]] = []
        for relation in snap.relations:
            bucket = groups.get(relation.kind)
            if bucket is None:
                continue
            for item in relation.targets:
                if not self.surgical.names_target(item.display, item.target):
                    continue
                rendered = self.surgical.render_target(
                    item.display, item.target, with_lane=True
                )
                bucket.append("- " + rendered)
                bead_id = _bound_bead_id(item.target, self.surgical.bound_beads)
                if bead_id:
                    related.append((relation.kind, bead_id))
        self.related_beads = tuple(dict.fromkeys(related))
        lines: list[str] = []
        for kind, heading in RELATION_HEADINGS:
            items = groups[kind]
            if not items:
                continue
            if not lines:
                lines.append("Related:")
            lines.append(f"{heading}:")
            lines.extend(items)
        return lines

    def render(self, request: AgentRequest) -> MirrorRender:
        snap = request.snapshot
        assert snap.title_parts is not None and snap.metadata is not None
        title, _ = self.inline(snap.title_parts)
        if not title:
            self.holds.append("media_capability")
        lines = [title]
        if self.policy == MirrorPolicy.bead:
            header = _locator_header(request, self.surgical.private_sources)
            if header:
                lines.append(header)
        metadata = _metadata(snap.metadata)
        if metadata:
            lines.append(self.protect(metadata))
        related = self._related_section(snap)
        if related:
            lines.extend(["", *related])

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
            related_beads=self.related_beads,
        )


def render_task_mirror(
    request: AgentRequest,
    policy: MirrorPolicy,
    *,
    links: LinkRenderer | None = None,
    image_labels: Mapping[int, str] | None = None,
    attachment_labels: Mapping[int, str] | None = None,
    private_sources: Iterable[str] = (),
    bound_beads: Mapping[str, str] | None = None,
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
    surgical = SurgicalLinks(
        frozenset(stem.casefold() for stem in private_sources),
        dict(bound_beads or {}),
    )
    hook = links if links is not None else surgical
    return _Renderer(request, policy, hook, labels or {}, surgical).render(request)


def instruction_sources(request: AgentRequest) -> tuple[str, ...]:
    """The notes whose standing instructions a task inherits, broadest first."""
    return tuple(
        entry.stem
        for entry in reversed(request.parent_chain)
        if entry.instructions is not None and entry.instructions.items
    )


def unreadable_instructions(
    request: AgentRequest, *, private_sources: Iterable[str] = ()
) -> tuple[tuple[str, str], ...]:
    """Each note whose instructions bob cannot read, nearest first, and why.

    The reason never quotes the note. When a private source is in the chain, the note
    is not named either, as in the instructions' own headings.
    """
    private = frozenset(stem.casefold() for stem in private_sources)
    hidden = _in_private_chain(request, private)
    return tuple(
        (
            "a note above this task" if hidden else entry.stem,
            entry.instructions.problems[0].message,
        )
        for entry in request.parent_chain
        if entry.instructions is not None and entry.instructions.problems
    )


def render_instructions(
    request: AgentRequest,
    policy: MirrorPolicy,
    *,
    private_sources: Iterable[str] = (),
    bound_beads: Mapping[str, str] | None = None,
) -> str | None:
    """The standing instructions a task inherits, or ``None`` without any.

    Broadest note first, so the nearest one comes last and wins a conflict. Links
    and text get the same protection as the task's own lines. This stays out of
    :class:`MirrorRender`, because editing a parent note must not change the mirror
    digest of every task beneath it. A note bob cannot read adds nothing here:
    dispatch has already refused it (:func:`bob_sase.scan.task_refusals`), and every
    other caller reports it (:func:`unreadable_instructions`).
    """
    notes = [
        (entry.stem, entry.instructions.items)
        for entry in reversed(request.parent_chain)
        if entry.instructions is not None and entry.instructions.items
    ]
    if not notes:
        return None
    private = frozenset(stem.casefold() for stem in private_sources)
    surgical = SurgicalLinks(private, dict(bound_beads or {}))
    renderer = _Renderer(
        request,
        policy,
        surgical,
        {},
        surgical,
        extra_parts=[item for _, items in notes for item in items],
    )

    def line(item: tuple[InlinePart, ...]) -> str:
        text = renderer.inline(item)[0]
        return _unlinked(text) if policy == MirrorPolicy.bead else text

    blocks = [
        (stem, "\n".join(f"- {line(item)}" for item in items)) for stem, items in notes
    ]
    if _in_private_chain(request, private):
        return "\n".join(body for _, body in blocks)
    return "\n\n".join(f"From {stem}:\n{body}" for stem, body in blocks)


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


def canonical_mirror_payload(
    render: MirrorRender,
    content_digests: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Canonical JSON payload behind a mirror digest (no paths, no bytes)."""
    known = dict(content_digests or {})
    attachments: list[dict[str, object]] = []
    for item in render.attachments:
        entry: dict[str, object] = {
            "label": item.label,
            "kind": item.source.kind,
            "ext": item.source.ext,
            "n": item.source.n,
        }
        sha = known.get(item.label)
        if sha:
            entry["sha256"] = sha
        attachments.append(entry)
    return {
        "text": render.text,
        "attachments": attachments,
        "holds": list(render.holds),
    }


def mirror_digest(
    render: MirrorRender,
    content_digests: Mapping[str, str] | None = None,
) -> str:
    """Hex sha256 over the canonical JSON of the ordered render.

    ``content_digests`` maps attachment label to its verified content sha256
    (the draft manifest, when bytes were exported). A preview without exports
    omits them; the ledger stores the content-bound digest at draft and redo
    time so a later re-render on changed bytes mismatches instead of
    silently drifting.
    """
    canonical = json.dumps(
        canonical_mirror_payload(render, content_digests),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_MARKDOWN_LINK: Final = re.compile(r"!?\[[^\]]*\]\(([^)]*)\)")
_FORBIDDEN_SCHEME: Final = re.compile(r"(?i)\b(?:mailto:|(?:file|obsidian|http)://)")


def _unlinked(text: str) -> str:
    """Reword link syntax that links nothing, as in "never use http:// or [[".

    Real links are withheld before this. :func:`leaks_links` cannot tell the two
    apart, and one trip stops all intake, so a sentence about links on a broad note
    must not reach every bead beneath it as written.
    """
    text = _FORBIDDEN_SCHEME.sub(lambda match: match[0].rstrip(":/"), text)
    return re.sub(r"\[(?=\[)", "[ ", text)


def leaks_links(text: str) -> bool:
    """True when bead or gate text still contains raw vault or forbidden-scheme links.

    Surgical renders may keep display text, ``bead:<id>`` rewrites, vetted
    ``https://`` autolinks, and the locator header. Harvest trips on wikilinks,
    markdown whose target is not ``https:`` or ``bead:``, and ``mailto:`` /
    ``file://`` / ``obsidian://`` / ``http://``.
    """
    if not text:
        return False
    if "[[" in text or _FORBIDDEN_SCHEME.search(text):
        return True
    for match in _MARKDOWN_LINK.finditer(text):
        dest = match.group(1).strip().strip("<>").split()[0] if match.group(1) else ""
        folded = dest.casefold()
        if folded.startswith(("https:", "bead:")):
            continue
        return True
    return False
